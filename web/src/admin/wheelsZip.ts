/**
 * Build the zip archive the existing wheel-upload endpoint expects.
 *
 * The backend deliberately accepts only a zip of root-level `.whl` entries
 * (it validates every name/tag before touching the wheelhouse), while the
 * admin selects several `.whl` files at once. This packs them as STORED
 * entries -- wheels are already compressed, so deflating again buys nothing.
 * It is a tiny, dependency-free writer on purpose: the web bundle has no zip
 * library and this is the only place that needs one.
 */

const CRC_TABLE = (() => {
  const table = new Uint32Array(256)
  for (let n = 0; n < 256; n += 1) {
    let value = n
    for (let bit = 0; bit < 8; bit += 1) {
      value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1
    }
    table[n] = value >>> 0
  }
  return table
})()

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff
  for (let i = 0; i < bytes.length; i += 1) {
    crc = CRC_TABLE[(crc ^ bytes[i]!) & 0xff]! ^ (crc >>> 8)
  }
  return (crc ^ 0xffffffff) >>> 0
}

interface Entry {
  name: Uint8Array
  data: Uint8Array
  crc: number
}

const LOCAL_HEADER = 30
const CENTRAL_HEADER = 46
const END_OF_CENTRAL_DIRECTORY = 22
/** Version 2.0: STORED entries, the minimum every unzip implementation reads. */
const VERSION = 20

/**
 * Read a file's bytes. ``Blob.arrayBuffer`` is the modern path; jsdom (the test
 * environment) only implements ``FileReader``, so that is the fallback.
 */
function readBytes(file: File): Promise<Uint8Array> {
  if (typeof file.arrayBuffer === 'function') {
    return file.arrayBuffer().then((buffer) => new Uint8Array(buffer))
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer))
    reader.onerror = () => reject(reader.error ?? new Error('cannot read file'))
    reader.readAsArrayBuffer(file)
  })
}

export async function buildWheelsZip(files: File[]): Promise<Blob> {
  const encoder = new TextEncoder()
  const entries: Entry[] = []
  for (const file of files) {
    const data = await readBytes(file)
    entries.push({ name: encoder.encode(file.name), data, crc: crc32(data) })
  }

  const localSize = entries.reduce(
    (sum, entry) => sum + LOCAL_HEADER + entry.name.length + entry.data.length,
    0,
  )
  const centralSize = entries.reduce(
    (sum, entry) => sum + CENTRAL_HEADER + entry.name.length,
    0,
  )
  const out = new Uint8Array(localSize + centralSize + END_OF_CENTRAL_DIRECTORY)
  const view = new DataView(out.buffer)
  let offset = 0

  const written: { entry: Entry; localOffset: number }[] = []
  for (const entry of entries) {
    const localOffset = offset
    view.setUint32(offset, 0x04034b50, true)
    view.setUint16(offset + 4, VERSION, true)
    view.setUint16(offset + 6, 0, true) // flags
    view.setUint16(offset + 8, 0, true) // STORED
    view.setUint16(offset + 10, 0, true) // mod time
    view.setUint16(offset + 12, 0, true) // mod date
    view.setUint32(offset + 14, entry.crc, true)
    view.setUint32(offset + 18, entry.data.length, true)
    view.setUint32(offset + 22, entry.data.length, true)
    view.setUint16(offset + 26, entry.name.length, true)
    view.setUint16(offset + 28, 0, true) // extra length
    offset += LOCAL_HEADER
    out.set(entry.name, offset)
    offset += entry.name.length
    out.set(entry.data, offset)
    offset += entry.data.length
    written.push({ entry, localOffset })
  }

  const centralOffset = offset
  for (const { entry, localOffset } of written) {
    view.setUint32(offset, 0x02014b50, true)
    view.setUint16(offset + 4, VERSION, true) // version made by
    view.setUint16(offset + 6, VERSION, true) // version needed
    view.setUint16(offset + 8, 0, true) // flags
    view.setUint16(offset + 10, 0, true) // STORED
    view.setUint16(offset + 12, 0, true) // mod time
    view.setUint16(offset + 14, 0, true) // mod date
    view.setUint32(offset + 16, entry.crc, true)
    view.setUint32(offset + 20, entry.data.length, true)
    view.setUint32(offset + 24, entry.data.length, true)
    view.setUint16(offset + 28, entry.name.length, true)
    view.setUint16(offset + 30, 0, true) // extra
    view.setUint16(offset + 32, 0, true) // comment
    view.setUint16(offset + 34, 0, true) // disk start
    view.setUint16(offset + 36, 0, true) // internal attributes
    view.setUint32(offset + 38, 0, true) // external attributes
    view.setUint32(offset + 42, localOffset, true)
    offset += CENTRAL_HEADER
    out.set(entry.name, offset)
    offset += entry.name.length
  }

  view.setUint32(offset, 0x06054b50, true)
  view.setUint16(offset + 4, 0, true) // this disk
  view.setUint16(offset + 6, 0, true) // central directory disk
  view.setUint16(offset + 8, entries.length, true)
  view.setUint16(offset + 10, entries.length, true)
  view.setUint32(offset + 12, offset - centralOffset, true)
  view.setUint32(offset + 16, centralOffset, true)
  view.setUint16(offset + 20, 0, true) // comment length

  return new Blob([out.buffer as ArrayBuffer], { type: 'application/zip' })
}