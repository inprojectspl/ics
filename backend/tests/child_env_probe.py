"""Prints the names of the environment variables it can see, as JSON (names only).

Run as a child by `test_semantic_secrets`, to show what a child process inherits."""

import json
import os

print(json.dumps(sorted(os.environ)))
