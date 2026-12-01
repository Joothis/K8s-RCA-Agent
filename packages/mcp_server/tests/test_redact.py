import pytest

from rca_mcp.redact import redact, redact_text

# Fake secrets are assembled at runtime so the repository never contains secret-shaped literals
# (keeps GitHub secret scanning / push protection quiet).
_PEM = "-----BEGIN RSA " + "PRIVATE KEY-----"
SECRETS = [
    "token: " + "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "dozjgNryP4J3jVmNHl0w5N",
    "AKIA" + "IOSFODNN7EXAMPLE",
    "aws_secret_access_key=" + "wJalrXUtnFEMI/K7MDENG/" + "bPxRfiCYEXAMPLEKEYAB",
    "Authorization: Bearer abcdefghijklmnop0123456789",
    "DB_PASSWORD=hunter2hunter2",
    "postgres://admin:s3cr3tpass@db:5432/app",
    "ghp" + "_" + "ABCDEF" + "X" * 30,
    "sk" + "-proj-" + "ABCD" + "Y" * 20,
    "data: QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5eg==",
    _PEM + "\nMIIEowIBAAKCAQEA\n-----END RSA " + "PRIVATE KEY-----",
]

LEAKS = [
    "hbGciOiJIUzI1NiJ9",
    "IOSFODNN7EXAMPLE",
    "wJalrXUtnFEMI",
    "abcdefghijklmnop0123456789",
    "hunter2hunter2",
    "s3cr3tpass",
    "ghp_ABCDEF",
    "sk-proj-ABCD",
    "QUJDREVGR0hJ",
    "MIIEowIBAAKCAQEA",
]


@pytest.mark.parametrize(("text", "leak"), list(zip(SECRETS, LEAKS, strict=True)))
def test_secret_patterns_are_redacted(text: str, leak: str) -> None:
    assert leak not in redact_text(text)


def test_ordinary_text_is_kept() -> None:
    line = "ERROR: invalid value for PORT: 'eighty' (expected integer) at app.py:42"
    assert redact_text(line) == line
    assert redact_text("Back-off pulling image nginx:1.27-alpne") == "Back-off pulling image nginx:1.27-alpne"


def test_redact_is_recursive() -> None:
    data = {"a": ["password=abc12345"], "b": {"c": "AKIA" + "IOSFODNN7EXAMPLE"}, "n": 3}
    out = redact(data)
    assert "abc12345" not in str(out)
    assert "AKIA" not in str(out)
    assert out["n"] == 3
