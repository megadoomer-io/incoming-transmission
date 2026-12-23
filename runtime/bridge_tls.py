#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.10"
# dependencies = ["truststore>=0.10"]
# ///
# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# bridge_tls: make HTTPS verify against the OS trust store (macOS keychain,
# Windows cert store, the distro CA bundle on Linux). uv-managed and python.org
# Pythons ship their own CA list, or none, so behind a TLS-inspecting proxy whose
# root CA lives only in the keychain they reject api.telegram.org. truststore
# swaps the ssl module's verification for the platform verifier.
#
# Each HTTPS entry point calls use_os_trust_store() from its __main__ block, so
# importing a module (as the tests do) never changes global ssl state. The shell
# helpers run their inline Python through this file as a script
# (`uv run --script bridge_tls.py - ARGS <<'PY'`), which gives them the same locked
# environment and trust store without a network resolve.


def use_os_trust_store():
    """Route ssl verification through the OS trust store. Returns False when
    truststore isn't installed (a plain `python3 x.py` run outside uv), which
    leaves the interpreter's default verification in place."""
    try:
        import truststore
    except ImportError:
        return False
    truststore.inject_into_ssl()
    return True


if __name__ == "__main__":
    import sys

    use_os_trust_store()
    code = sys.stdin.read()
    sys.argv = ["-"] + sys.argv[2:]
    exec(compile(code, "<stdin>", "exec"), {"__name__": "__main__"})
