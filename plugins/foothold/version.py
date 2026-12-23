# __version__ is read by DCSServerBot's core as the plugin's DATABASE SCHEMA version
# (core/plugin.py expects "major.minor" and logs "migrated to version ..." when it changes).
# The plugin has no tables; change it only together with a database change.
__version__ = "1.0"

# Last version of the previous major, read by core/plugin.py::_init_db when this plugin
# bumps its major (only read on a major mismatch).
SCHEMA_PREVIOUS_TOP = "0.1"

# The plugin's own release, shown in the report embed footer. DCSServerBot does not read it.
PLUGIN_RELEASE = "1.0"
