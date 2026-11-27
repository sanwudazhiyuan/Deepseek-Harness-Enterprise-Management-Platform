import pytest

from platform_api.services.python_requirements import validate_requirements


def test_strict_accepts_pinned_lines_and_normalises():
    text = (
        "  numpy==1.26.4  \n"
        "\n"
        "# a full-line comment\n"
        "scipy==1.11.0  # inline pin comment\n"
        "Pillow[extra1,extra2]==10.2.0\n"
    )
    assert validate_requirements(text) == (
        "numpy==1.26.4\nscipy==1.11.0\nPillow[extra1,extra2]==10.2.0"
    )


def test_empty_input_normalises_to_empty_string():
    assert validate_requirements("") == ""
    assert validate_requirements("   \n\t\n# only a comment\n") == ""


def test_strict_preserves_name_case():
    assert validate_requirements("MyPackage==1.0") == "MyPackage==1.0"


@pytest.mark.parametrize(
    "line",
    [
        "https://example.com/pkg.whl",
        "git+https://github.com/org/repo.git",
        "-e .",
        "--index-url https://example.com/simple",
        "--extra-index-url https://example.com/simple",
        "-r other.txt",
        "-c constraints.txt",
        "numpy; python_version >= '3.11'",
        "numpy>=1.26",
        "numpy",
        "numpy~=1.26.4",
        "numpy===1.26.4",
        "numpy==1.26.4,<2.0",
        "numpy==1.26.4 >=1.0",
        "numpy==1.26.4<!-- bad",
        "-",
    ],
)
def test_strict_rejects_non_pinned_entries(line):
    with pytest.raises(ValueError) as excinfo:
        validate_requirements(line)
    assert line in str(excinfo.value)


def test_strict_rejects_whitespace_in_version():
    with pytest.raises(ValueError):
        validate_requirements("numpy==1.26 4")


@pytest.mark.parametrize(
    "line",
    [
        "numpy==1.0\x00",
        "numpy==1.0\\",
        "numpy==1.0@https://evil/x",
        "numpy==1.0'",
    ],
)
def test_strict_rejects_unsafe_version_characters(line):
    with pytest.raises(ValueError):
        validate_requirements(line)


@pytest.mark.parametrize("line", ["numpy==1!2.0", "numpy==1.0+local"])
def test_strict_accepts_epoch_and_local_versions(line):
    assert validate_requirements(line) == line


@pytest.mark.parametrize("line", ["numpy==1.*", "numpy==1.26.*", "numpy==*"])
def test_strict_rejects_wildcard_pins(line):
    # A wildcard is a range, not a pin: it breaks the entrypoint's skip-marker
    # assumption and can never match a wheel in the offline coverage check.
    with pytest.raises(ValueError) as excinfo:
        validate_requirements(line)
    assert line in str(excinfo.value)


def test_allow_ranges_keeps_wildcards():
    assert validate_requirements("numpy==1.*", allow_ranges=True) == "numpy==1.*"


def test_allow_ranges_accepts_ranges_and_bare_names():
    text = "\n".join(
        [
            "requests",
            "flask>=2.0",
            "numpy>=1.26,<2.0",
            "scipy~=1.11",
            "pkg[extra]!=1.0",
            "oldpkg>=1!2.0,<2",
        ]
    )
    assert validate_requirements(text, allow_ranges=True) == text


def test_allow_ranges_normalises_comments_and_crlf():
    text = (
        "\r\n".join(
            [
                "requests  # unpinned",
                "",
                "# comment",
                "flask>=2.0  # range",
                "numpy>=1.26,<2.0",
            ]
        )
        + "\r\n"
    )
    assert validate_requirements(text, allow_ranges=True) == (
        "requests\nflask>=2.0\nnumpy>=1.26,<2.0"
    )


@pytest.mark.parametrize(
    "line",
    [
        "https://example.com/pkg.whl",
        "git+https://github.com/org/repo.git",
        "-e .",
        "--index-url https://example.com/simple",
        "-r other.txt",
        "requests; python_version >= '3.11'",
        "requests >= 2.0",
        "requests>= 2.0",
    ],
)
def test_allow_ranges_still_rejects_unsafe_entries(line):
    with pytest.raises(ValueError) as excinfo:
        validate_requirements(line, allow_ranges=True)
    assert line in str(excinfo.value)


def test_error_names_the_normalised_offending_line():
    text = "numpy==1.26.4\nhttps://example.com/pkg.whl"
    with pytest.raises(ValueError) as excinfo:
        validate_requirements(text)
    assert "https://example.com/pkg.whl" in str(excinfo.value)
