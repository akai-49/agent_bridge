import os
from unittest.mock import patch


def allow_serving(tc):
    if os.name != "nt":
        return
    for target, ret in (
        ("server.responder.check_can_serve", None),
        ("server.responder.find_claude", "claude"),
    ):
        p = patch(target, return_value=ret)
        p.start()
        tc.addCleanup(p.stop)


def assert_denies(tc, rules):
    for r in ("Read(/etc/**)", "Read(**/.env*)", "Read(**/.git/**)",
              "Grep(**/.env*)", "Glob(**/.env*)", "Read(**/*.pem)", "Bash", "Write", "Edit"):
        tc.assertIn(r, rules.split(","))
