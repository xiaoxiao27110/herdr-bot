"""herdr-bot test suite."""

import atexit
import os
import shutil
import tempfile

# Isolate default HQ workspace config writes during test runs so tests never
# pollute the host user's ~/.config/herdr-bot/default_hq.
if not os.environ.get("HERDR_BOT_CONFIG_HOME"):
    _TEST_CONFIG_HOME = tempfile.mkdtemp(prefix="herdr-bot-test-cfg-")
    os.environ["HERDR_BOT_CONFIG_HOME"] = _TEST_CONFIG_HOME
    atexit.register(shutil.rmtree, _TEST_CONFIG_HOME, True)
