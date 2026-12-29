"""CLI settings, provider credentials, model and mode commands."""

from __future__ import annotations

from getpass import getpass

from .config import (
    PROVIDER_KEY_FIELDS,
    PROVIDER_MODEL_HINTS,
    SUPPORTED_PROVIDERS,
    configured_key_indices,
    get_configured_key,
    get_provider,
    get_provider_key,
    provider_label,
    provider_requires_key,
    save_config,
)
from .groq_client import GroqClient
from .presentation import PlainRenderer
from .providers.google_vertex import google_vertex_settings
from .providers.ollama import ollama_base_url
from .security import VALID_MODES, resolve_filter_policy
from .ui import _mask


class SettingsCommandsMixin:
    def _settings_renderer(self):
        return getattr(self, "renderer", None) or PlainRenderer()

    def _cmd_keys(self, arg: str) -> None:
        provider = get_provider(self.cfg)
        if not provider_requires_key(provider):
            self._settings_renderer().message("Ollama uses a local endpoint without an API key.")
            return
        if provider != "groq":
            if arg.strip():
                self._settings_renderer().message("Usage: /keys")
                return
            current = get_provider_key(self.cfg, provider)
            self._settings_renderer().message(
                f"\n{provider} key (input hidden; blank keeps current value)"
            )
            self._settings_renderer().message(f"  key: {_mask(current)}")
            value = getpass(f"  {provider} key: ").strip()
            if value:
                self.cfg[PROVIDER_KEY_FIELDS[provider]] = value
                save_config(self.cfg)
            self._rebuild_agents()
            return

        parts = arg.split()
        if parts and parts[0].lower() == "use":
            try:
                idx = int(parts[1])
                if idx not in (1, 2, 3):
                    raise ValueError
            except (IndexError, ValueError):
                self._settings_renderer().message("Usage: /keys use <1|2|3>")
                return
            if not get_configured_key(self.cfg, idx):
                self._settings_renderer().message(f"Key {idx} is empty.")
                return
            self.cfg["active_key_index"] = idx
            save_config(self.cfg)
            self._rebuild_agents()
            self._settings_renderer().message(f"Preferred Groq key: {idx}")
            return

        self._settings_renderer().message("\nGroq keys (input hidden; blank keeps current value)")
        self._settings_renderer().message(
            "Free-tier note: GPT-OSS models commonly have an 8,000 tokens/minute limit; "
            "limits vary by model and organization. Runs may pause and take longer."
        )
        for i in (1, 2, 3):
            current = get_configured_key(self.cfg, i)
            self._settings_renderer().message(f"  {i}: {_mask(current)}")
        for i in (1, 2, 3):
            value = getpass(f"  Key {i}: ").strip()
            if value:
                self.cfg[f"groq_key_{i}"] = value
        configured = configured_key_indices(self.cfg)
        if configured and self.cfg.get("active_key_index") not in configured:
            self.cfg["active_key_index"] = configured[0]
        save_config(self.cfg)
        self._rebuild_agents()

    def _cmd_models(self) -> None:
        if not self._ensure_key():
            return
        assert self.executor is not None
        provider = get_provider(self.cfg)
        client = GroqClient(self.cfg, self.cfg["main_model"], self.cfg.get("temperature", 0.2))
        try:
            models = client.list_models()
        except Exception as exc:
            self._settings_renderer().message(str(exc), error=True)
            hints = PROVIDER_MODEL_HINTS.get(provider, [])
            if hints:
                self._settings_renderer().message(f"Offline hints: {', '.join(hints)}")
            else:
                self._settings_renderer().message(
                    f"{provider} model IDs are discovered live; check the provider console/docs "
                    "if the catalogue cannot be fetched."
                )
            return
        self._settings_renderer().message(f"\n{provider} models ({len(models)}):")
        for model in models:
            marker = "*" if model == self.cfg["main_model"] else "-"
            self._settings_renderer().message(f"  {marker} {model}")
        self._settings_renderer().message("\nChange model with /config.")

    def _cmd_config(self) -> None:
        provider = get_provider(self.cfg)
        keys = (
            "provider",
            "main_model",
            "fast_model",
            "max_agent_steps",
            "max_tool_calls",
            "max_fix_loops",
            "temperature",
            "git_auto_commit",
            "git_auto_push",
            "verify_after_changes",
            "verification_scope",
            "command_timeout",
            "execution_backend",
            "proot_rootfs",
            "project_dir",
        )
        rows = [(key, self.cfg.get(key)) for key in keys]
        rows.append(("git_filter_policy", resolve_filter_policy(self.cfg.get("git_filter_policy"))))
        if provider == "agentrouter":
            rows.append(("agentrouter_base_url", self.cfg.get("agentrouter_base_url")))
        elif provider == "ollama":
            try:
                endpoint = ollama_base_url(self.cfg)
            except ValueError:
                endpoint = "invalid loopback URL"
            rows.append(("ollama_base_url", endpoint))
        elif provider == "google-vertex":
            try:
                vertex = google_vertex_settings(self.cfg)
            except ValueError:
                rows.append(("google_vertex_endpoint", "invalid project/location"))
            else:
                rows.append(("google_vertex_project", vertex.project or "(express mode)"))
                rows.append(("google_vertex_location", vertex.location))
                rows.append(("google_vertex_api_version", vertex.api_version))
        rows.append(("mode", self.mode))
        self._settings_renderer().render_fields("Sable config (effective values)", rows)
        self._settings_renderer().message(
            "CLI --mode/--verify overrides apply only to this process. Config file: ~/.sable/config.json"
        )
        self._settings_renderer().message(
            "Enter model IDs for the active provider; blank keeps current values."
        )

        # Keep the long-standing two model prompts first so scripted/test input
        # written for older Sable releases remains valid.
        main_model = self._readline("main_model: ").strip()
        fast_model = self._readline("fast_model: ").strip()
        updated = dict(self.cfg)
        if main_model:
            updated["main_model"] = main_model
        if fast_model:
            updated["fast_model"] = fast_model

        # Provider selection is an optional extension to the legacy /config flow.
        # EOF means an older scripted interaction supplied only the two model lines.
        try:
            requested_provider = (
                self._readline(f"provider [{'/'.join(SUPPORTED_PROVIDERS)}] ({provider}): ")
                .strip()
                .lower()
            )
        except EOFError:
            requested_provider = ""

        if requested_provider:
            if requested_provider not in SUPPORTED_PROVIDERS:
                self._settings_renderer().message(
                    f"Unknown provider '{requested_provider}'. Choose: "
                    f"{', '.join(SUPPORTED_PROVIDERS)}",
                    error=True,
                )
                return
            updated["provider"] = provider = requested_provider

        if provider in {"agentrouter", "ollama"}:
            endpoint_key = f"{provider}_base_url"
            try:
                base_url = self._readline(f"{endpoint_key}: ").strip()
            except EOFError:
                base_url = ""
            if base_url:
                updated[endpoint_key] = base_url
            if provider == "ollama":
                try:
                    ollama_base_url(updated)
                except ValueError as exc:
                    self._settings_renderer().message(str(exc), error=True)
                    return

        if provider == "google-vertex":
            for key in ("google_vertex_project", "google_vertex_location"):
                try:
                    value = self._readline(f"{key}: ").strip()
                except EOFError:
                    value = ""
                if value:
                    updated[key] = value
            try:
                google_vertex_settings(updated)
            except ValueError as exc:
                self._settings_renderer().message(str(exc), error=True)
                return

        if updated != self.cfg:
            save_config(updated)
            self.cfg.update(updated)
            self._rebuild_agents()
            commands = "/keys and /models" if provider_requires_key(provider) else "/models"
            self._settings_renderer().message(
                f"Provider/model config updated: {provider_label(provider)}. "
                f"Run {commands} if needed."
            )
        else:
            self._settings_renderer().message("Config unchanged.")

    def _cmd_mode(self, arg: str) -> None:
        mode = arg.strip().lower()
        if not mode:
            self._settings_renderer().message(f"Mode: {self.mode}")
            return
        if mode not in VALID_MODES:
            self._settings_renderer().message("Usage: /mode plan|build|yolo")
            return
        old_mode = self.mode
        self.mode = mode
        orchestrator = getattr(self, "orchestrator", None)
        if orchestrator is not None and hasattr(
            getattr(orchestrator, "main", None), "note_mode_change"
        ):
            orchestrator.main.note_mode_change(old_mode, mode)
        self.cfg["mode"] = mode
        save_config(self.cfg)
        warning = (
            " High-risk local actions are now requestable through approval."
            if mode == "yolo"
            else ""
        )
        self._settings_renderer().message(f"Mode set to {mode}.{warning}")

    def _cmd_verify(self, arg: str) -> None:
        value = arg.strip().lower()
        if value.startswith("scope "):
            value = value.split(None, 1)[1].strip()
        if value in {"on", "1", "true"}:
            self.verify_enabled = True
        elif value in {"off", "0", "false"}:
            self.verify_enabled = False
        elif value in {"quick", "affected", "full"}:
            self.verification_scope = value
        elif value:
            self._settings_renderer().message(
                "Usage: /verify on|off|quick|affected|full or /verify scope <scope>"
            )
            return
        self.cfg["verify_after_changes"] = self.verify_enabled
        self.cfg["verification_scope"] = self.verification_scope
        save_config(self.cfg)
        self._settings_renderer().message(
            f"Verification: {'ON' if self.verify_enabled else 'OFF'} ({self.verification_scope})"
        )

    def _cmd_model(self, arg: str) -> None:
        parts = arg.strip().split()
        slot = "main_model"
        if parts and parts[0].lower() == "fast":
            slot = "fast_model"
            parts = parts[1:]
        if not parts:
            self._settings_renderer().message(
                f"Provider: {provider_label(get_provider(self.cfg))}\n"
                f"Main model: {self.cfg.get('main_model')}\n"
                f"Fast model: {self.cfg.get('fast_model')}\n"
                "Switch with /model <name> or /model fast <name>; list with /models."
            )
            return
        name = " ".join(parts).strip()
        if not name or len(name) > 200 or any(ord(c) < 33 or ord(c) == 127 for c in name):
            self._settings_renderer().message("Usage: /model [fast] <name>", error=True)
            return
        self.cfg[slot] = name
        save_config(self.cfg)
        self._rebuild_agents()
        self._settings_renderer().message(f"{slot} set to {name} (saved).")

    def _cmd_provider(self, arg: str) -> None:
        name = arg.strip().lower()
        if not name:
            self._settings_renderer().message(
                f"Provider: {provider_label(get_provider(self.cfg))} ({get_provider(self.cfg)})\n"
                f"Available: {', '.join(SUPPORTED_PROVIDERS)}\n"
                "Switch with /provider <name>; then /keys and /models if needed."
            )
            return
        if name not in SUPPORTED_PROVIDERS:
            self._settings_renderer().message(
                f"Unknown provider '{name}'. Choose: {', '.join(SUPPORTED_PROVIDERS)}",
                error=True,
            )
            return
        self.cfg["provider"] = name
        save_config(self.cfg)
        self._rebuild_agents()
        hint = (
            " Run /keys and /models if needed."
            if provider_requires_key(name)
            else " Local, no key needed; /models lists installed models."
        )
        self._settings_renderer().message(f"Provider set to {provider_label(name)} (saved).{hint}")
