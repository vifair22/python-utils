"""
config_module.py

YAML-based configuration management with schema validation and singleton access.

The library ships a default required_keys.yaml (main->logging, main->database,
Pushover->notifications).  Consuming applications can extend the schema by
calling set_app_required_keys() with additional sections before AppGuard.init().

Config uses a three-level hierarchy: section -> subsection -> keys, matching
the Rust implementation.

Usage:
    from python_utils.config_module import Config

    cfg = Config.get()
    db_name  = cfg.get_str("main", "database", "db_name")
    token    = cfg.get_str("Pushover", "notifications", "token")
    all_cfg  = cfg.get_all()
"""

import os
import sys
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, List, Optional

import yaml

from python_utils.log_module import set_log_level

# ---------------------------------------------------------------------------
# Required-keys schema: section -> subsection -> [keys]
# ---------------------------------------------------------------------------

# Library defaults, loaded from the shipped required_keys.yaml
_LIB_REQUIRED_KEYS_PATH = Path(__file__).resolve().parent.parent / "required_keys.yaml"

# Extension keys set by the consuming application
_ext_required_keys: Optional[Dict[str, Dict[str, List[str]]]] = None


def _load_lib_required_keys() -> Dict[str, Dict[str, List[str]]]:
    """Load the library's built-in required_keys.yaml."""
    try:
        with open(_LIB_REQUIRED_KEYS_PATH, "r") as f:
            data = yaml.safe_load(f)
        if data is None:
            return {}
        return data
    except Exception as e:
        _error_and_exit(f"Error: cannot read library required_keys.yaml: {e}")


def set_app_required_keys(path: str) -> None:
    """
    Register an application-specific required_keys.yaml to extend the
    library defaults.  Must be called before Config.get().

    Args:
        path: Filesystem path to the app's required_keys.yaml.
    """
    global _ext_required_keys
    if _ext_required_keys is not None:
        _error_and_exit("Error: set_app_required_keys() called multiple times")

    try:
        with open(path, "r") as f:
            data = yaml.safe_load(f)
        _ext_required_keys = data if data else {}
    except Exception as e:
        _error_and_exit(f"Error: cannot read app required_keys.yaml '{path}': {e}")


def _merge_required_keys() -> Dict[str, Dict[str, List[str]]]:
    """Merge library defaults with optional app extensions."""
    defaults = _load_lib_required_keys()

    if _ext_required_keys is None or not _ext_required_keys:
        return defaults

    for section, ext_submap in _ext_required_keys.items():
        if section in defaults:
            for subsec, keys in ext_submap.items():
                if subsec in defaults[section]:
                    _error_and_exit(
                        f"Extension attempted to override default subsection "
                        f"'{subsec}' in section '{section}'"
                    )
                # Check for duplicate keys
                seen = set()
                for key in keys:
                    if key in seen:
                        _error_and_exit(
                            f"Extension has duplicate key '{key}' in "
                            f"subsection '{subsec}' of section '{section}'"
                        )
                    seen.add(key)
                defaults[section][subsec] = keys
        else:
            # New section — still check for duplicate keys
            for subsec, keys in ext_submap.items():
                seen = set()
                for key in keys:
                    if key in seen:
                        _error_and_exit(
                            f"Extension has duplicate key '{key}' in "
                            f"subsection '{subsec}' of new section '{section}'"
                        )
                    seen.add(key)
            defaults[section] = ext_submap

    return defaults


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _error_and_exit(msg: str) -> None:
    """Print a fatal error to stderr and exit."""
    print(msg, file=sys.stderr)
    sys.exit(1)


def _find_config_path() -> Path:
    """Locate config.yaml next to the running script / entry point."""
    # Use the directory of the top-level script
    main_mod = sys.modules.get("__main__")
    if main_mod and hasattr(main_mod, "__file__") and main_mod.__file__:
        return Path(main_mod.__file__).resolve().parent / "config.yaml"
    # Fallback to cwd
    return Path.cwd() / "config.yaml"


# ---------------------------------------------------------------------------
# Load & validate
# ---------------------------------------------------------------------------

def _load_config(required_keys: Dict[str, Dict[str, List[str]]]) -> Dict[str, Any]:
    """
    Load config.yaml.  If the file does not exist, generate a blank template
    from the required-keys schema, write it to disk, and exit with instructions.
    """
    conf_path = _find_config_path()

    if not conf_path.exists():
        # Build a blank template from the schema
        template: Dict[str, Any] = {}
        for section, subs in required_keys.items():
            sub_map: Dict[str, Any] = {}
            for subsec, keys in subs.items():
                key_map = {k: "" for k in keys}
                sub_map[subsec] = key_map
            template[section] = sub_map

        yaml_str = yaml.dump(template, default_flow_style=False, sort_keys=False)
        conf_path.write_text(yaml_str)

        print(
            f"No config.yaml found — wrote a template to '{conf_path}' — "
            f"please fill it in and restart.",
            file=sys.stderr,
        )
        print("Expected schema:", file=sys.stderr)
        print(yaml_str)
        sys.exit(1)

    try:
        with open(conf_path, "r") as f:
            data = yaml.safe_load(f)
        if data is None:
            _error_and_exit(f"Error: config file '{conf_path}' is empty")
        return data
    except yaml.YAMLError as e:
        _error_and_exit(f"Error: failed to parse config file '{conf_path}': {e}")


def _validate_config(
    config: Dict[str, Any],
    required_keys: Dict[str, Dict[str, List[str]]],
) -> None:
    """
    Ensure every required key exists and is non-null / non-empty-string /
    non-empty-list.  Matches the Rust implementation's validation.
    """
    for section, subs in required_keys.items():
        if section not in config:
            _error_and_exit(f"Error: missing '{section}' section in config")

        sec_map = config[section]
        for subsec, keys in subs.items():
            if subsec not in sec_map:
                _error_and_exit(
                    f"Error: missing '{subsec}' subsection in '{section}' section"
                )

            sub_map = sec_map[subsec]
            for key in keys:
                if key not in sub_map:
                    _error_and_exit(
                        f"Error: missing key '{key}' under "
                        f"'{section} -> {subsec}'"
                    )
                val = sub_map[key]
                if val is None:
                    _error_and_exit(
                        f"Error: value for key '{key}' under "
                        f"'{section} -> {subsec}' is null"
                    )
                if isinstance(val, str) and not val.strip():
                    _error_and_exit(
                        f"Error: string value for key '{key}' under "
                        f"'{section} -> {subsec}' is empty"
                    )
                if isinstance(val, list) and len(val) == 0:
                    _error_and_exit(
                        f"Error: list for key '{key}' under "
                        f"'{section} -> {subsec}' is empty"
                    )


# ---------------------------------------------------------------------------
# Singleton Config
# ---------------------------------------------------------------------------

class Config:
    """
    Singleton configuration manager.

    Access via Config.get() after AppGuard.init() has been called.
    """

    _instance: Optional["Config"] = None

    def __new__(cls) -> "Config":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialize()
        return cls._instance

    def _initialize(self) -> None:
        required = _merge_required_keys()
        raw = _load_config(required)
        _validate_config(raw, required)
        self._config: MappingProxyType[str, Any] = MappingProxyType(raw)

        # Apply log level from config
        main = self._config.get("main", {})
        logging_sec = main.get("logging", {})
        log_level = logging_sec.get("log_level", "debug")
        set_log_level(log_level)

    @classmethod
    def get(cls) -> "Config":
        """Return the singleton Config instance."""
        return cls()

    def get_str(self, section: str, subsection: str, key: str) -> str:
        """
        Fetch a string value, or exit if missing / not a string.
        """
        sub = self.get_subsection(section, subsection)
        if sub is None:
            _error_and_exit(f"Missing {section} -> {subsection} -> {key}")
        val = sub.get(key)
        if val is None or not isinstance(val, str):
            _error_and_exit(f"{section} -> {subsection} -> {key} must be a string")
        return val

    def get_str_list(self, section: str, subsection: str, key: str) -> List[str]:
        """
        Fetch a list of strings, or exit if missing / not a list of strings.
        """
        sub = self.get_subsection(section, subsection)
        if sub is None:
            _error_and_exit(f"Missing {section} -> {subsection} -> {key}")
        val = sub.get(key)
        if not isinstance(val, list):
            _error_and_exit(
                f"{section} -> {subsection} -> {key} must be a list of strings"
            )
        for item in val:
            if not isinstance(item, str):
                _error_and_exit(
                    f"{section} -> {subsection} -> {key} list items must be strings"
                )
        return val

    def get_subsection(
        self, section: str, subsection: str
    ) -> Optional[Dict[str, Any]]:
        """Return a subsection dict, or None if missing."""
        sec = self._config.get(section)
        if sec is None:
            return None
        return sec.get(subsection)

    def get_section(self, section: str) -> Dict[str, Any]:
        """Return an entire section dict."""
        return self._config.get(section, {})

    def get_all(self) -> MappingProxyType[str, Any]:
        """Return the entire config as an immutable mapping."""
        return self._config
