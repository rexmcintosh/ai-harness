"""The shared backlog store: Notion (the one list since the 2026 HQ cutover) or the old YAML files.

Every program that reads or writes the shared backlog goes through this package, either by
importing it (backlog-run) or through the `backlog` command (`/close`, the Attain Prep
feedback sync, the morning snapshot). It is the only holder of the scoped Notion key.
"""
