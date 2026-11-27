// SPIKE ONLY — remove in M1/M3.
//
// dsh 0.2.2-rc.1 swallows the file-upload storage error: the HTTP route turns
// it into a JSON body for small uploads and aborts the stream for large ones,
// but never logs it. This observer wraps the fileUploads service and writes
// that same error (with the request's session and file name) to the dsh
// process log, so check_edge.py can prove a 502 abort originated inside dsh
// instead of accepting any non-404/413 status. It does not change behavior:
// the original error is rethrown unchanged.
export const name = 'spike-upload-observer'
export const inject = ['fileUploads']

export function apply(ctx) {
  const service = ctx.fileUploads
  if (service === undefined || typeof service.uploadStream !== 'function') return
  const original = service.uploadStream
  service.uploadStream = async function observedUploadStream(request) {
    try {
      return await original.call(this, request)
    } catch (error) {
      const message = error instanceof Error ? `${error.name}: ${error.message}` : String(error)
      console.error(
        `[spike-upload-observer] upload failed sessionId=${request?.sessionId ?? 'unknown'} ` +
          `name=${request?.name ?? 'unnamed'} ${message}`,
      )
      throw error
    }
  }
}