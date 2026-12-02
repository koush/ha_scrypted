"""Config flow for Scrypted integration."""

from typing import Any
from urllib.parse import quote

from scrypted_sdk import ScryptedDeviceType, ScryptedInterface
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import (
    CONF_HOST,
    CONF_ICON,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    IconSelector,
    IconSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import slugify

from .const import (
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_DEVICE_TYPES,
    CONF_ENABLE_ENTITIES,
    CONF_EXCLUDED_PLUGINS,
    CONF_SCRYPTED_NVR,
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
    EXCLUDED_DEVICE_TYPES,
    HA_PLUGIN_ID,
)
from .http import retrieve_token

# All scrypted device types a user might want mirrored as entities
# (server plumbing types are not offered).
DEVICE_TYPE_OPTIONS = sorted(
    device_type.value
    for device_type in ScryptedDeviceType
    if device_type.value not in EXCLUDED_DEVICE_TYPES
)


def _plugin_options(
    entry: config_entries.ConfigEntry, selected: list[str]
) -> list[SelectOptionDict]:
    """Return the choices for the plugin exclusion option.

    Live plugins that own at least one device of a type the options offer,
    labelled with their plugin device's name, plus every already-selected
    plugin so a saved choice stays visible when the server no longer reports
    it or is disconnected.
    """
    labels = {plugin_id: plugin_id for plugin_id in selected}
    runtime_data = getattr(entry, "runtime_data", None)
    client = runtime_data.client if runtime_data else None
    if client is not None and client.sdk is not None:
        system_manager = client.sdk.systemManager
        devices = [
            device
            for device_id in system_manager.getSystemState()
            if (device := system_manager.getDeviceById(device_id)) is not None
        ]
        names = {
            device.pluginId: device.name
            for device in devices
            if ScryptedInterface.ScryptedPlugin.value in (device.interfaces or [])
        }
        for device in devices:
            plugin_id = device.pluginId
            if (
                not plugin_id
                # always excluded, so never offered
                or plugin_id == HA_PLUGIN_ID
                or device.type not in DEVICE_TYPE_OPTIONS
            ):
                continue
            name = names.get(plugin_id)
            labels[plugin_id] = f"{name} ({plugin_id})" if name else plugin_id
    return [
        SelectOptionDict(value=plugin_id, label=label)
        for plugin_id, label in sorted(labels.items(), key=lambda item: item[1].lower())
    ]


def text_selector(selector_type: TextSelectorType) -> TextSelector:
    """Create a text selector."""
    return TextSelector(TextSelectorConfig(type=selector_type))


def _get_config_schema(
    default: dict[str, Any] | None,
    *,
    auto_register_default: bool = False,
    include_nvr: bool = False,
    include_auto_register: bool = False,
) -> vol.Schema:
    """Get config schema."""
    if not default:
        default = {}
    auto_register_value = default.get(
        CONF_AUTO_REGISTER_RESOURCES, auto_register_default
    )
    schema: dict[Any, Any] = {
        vol.Required(
            CONF_NAME, default=default.get(CONF_NAME, DOMAIN.title())
        ): text_selector(TextSelectorType.TEXT),
        vol.Required(
            CONF_ICON, default=default.get(CONF_ICON, "mdi:memory")
        ): IconSelector(IconSelectorConfig()),
        vol.Required(CONF_HOST, default=default.get(CONF_HOST)): text_selector(
            TextSelectorType.TEXT
        ),
        vol.Required(CONF_USERNAME, default=default.get(CONF_USERNAME)): text_selector(
            TextSelectorType.TEXT
        ),
        vol.Required(CONF_PASSWORD, default=default.get(CONF_PASSWORD)): text_selector(
            TextSelectorType.PASSWORD
        ),
    }
    if include_nvr:
        schema[
            vol.Optional(
                CONF_SCRYPTED_NVR, default=default.get(CONF_SCRYPTED_NVR, False)
            )
        ] = bool
    if include_auto_register:
        schema[
            vol.Required(CONF_AUTO_REGISTER_RESOURCES, default=auto_register_value)
        ] = bool
    return vol.Schema(schema)


def entry_unique_id(data: dict[str, Any]) -> str:
    """Identify an entry by server and Scrypted user.

    One server can be added once per user, e.g. a full and a restricted user
    for different Home Assistant users. Host and username are percent-encoded
    and joined by "/", which neither encoded part can contain, so distinct
    pairs never share an ID (slugifying merged "ha-full" with "ha_full").
    Hosts are case-insensitive; usernames are kept as entered. Entries from
    before credentials were stored have no username and stay keyed by host.
    """
    if username := data.get(CONF_USERNAME):
        host = quote(data[CONF_HOST].lower(), safe="")
        return f"{host}/{quote(username, safe='')}"
    return slugify(data[CONF_HOST])


class ScryptedConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a Scrypted config flow."""

    VERSION = 1
    # 2: unique_id covers the username as well as the host.
    # 3: collision-free unique_id encoding; entry-specific token sensor ID.
    MINOR_VERSION = 3

    async def validate_input(self, data: dict[str, Any]) -> bool:
        """Validate that the host is valid."""
        session = async_get_clientsession(self.hass, verify_ssl=False)
        required_keys = [
            CONF_HOST,
            CONF_ICON,
            CONF_NAME,
            CONF_USERNAME,
        ]
        if CONF_AUTO_REGISTER_RESOURCES in data:
            required_keys.append(CONF_AUTO_REGISTER_RESOURCES)
        for key in required_keys:
            if key not in data:
                return False
        try:
            await retrieve_token(data, session)
        except ValueError:
            return False

        return True

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Handle user flow."""
        errors = {}
        if user_input is not None and CONF_USERNAME in user_input:
            if await self.validate_input(user_input):
                await self.async_set_unique_id(entry_unique_id(user_input))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input[CONF_HOST], data=user_input
                )
            errors["base"] = "invalid_host_or_credentials"

        return self.async_show_form(
            step_id="user",
            data_schema=_get_config_schema(
                user_input,
                auto_register_default=self._async_auto_register_default(user_input),
                include_nvr=True,
                include_auto_register=True,
            ),
            errors=errors,
        )

    async_step_import = async_step_user

    async def async_step_reauth(
        self, _: dict[str, Any] | None
    ) -> config_entries.FlowResult:
        """Handle reauth flow."""
        if CONF_PASSWORD not in self.context["data"]:
            return await self.async_step_upgrade()
        return await self.async_step_credentials()

    async def _async_step_reauth(
        self, step_id: str, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Handle reauth step."""
        errors = {}
        if user_input is not None:
            if await self.validate_input(user_input):
                unique_id = entry_unique_id(user_input)
                config_entry = self.hass.config_entries.async_get_entry(
                    self.context["entry_id"]
                )
                assert config_entry
                if not any(
                    entry
                    for entry in self.hass.config_entries.async_entries(DOMAIN)
                    if entry != config_entry and entry.unique_id == unique_id
                ):
                    # Keep options this form does not collect (the entity
                    # options); let the fields it does collect win.
                    options = dict(config_entry.options)
                    for key in (CONF_SCRYPTED_NVR, CONF_AUTO_REGISTER_RESOURCES):
                        if key in user_input:
                            options[key] = user_input[key]
                    self.hass.config_entries.async_update_entry(
                        config_entry,
                        data=user_input,
                        options=options,
                        unique_id=unique_id,
                    )
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(config_entry.entry_id)
                    )
                    return self.async_abort(reason="success")

                errors["base"] = "already_configured"

            if not errors:
                errors["base"] = "invalid_host_or_credentials"

        defaults = user_input or self.context["data"]
        include_auto = step_id != "credentials"
        include_nvr = step_id != "credentials"

        return self.async_show_form(
            step_id=step_id,
            data_schema=_get_config_schema(
                defaults,
                auto_register_default=self._async_auto_register_default(defaults),
                include_nvr=include_nvr,
                include_auto_register=include_auto,
            ),
            errors=errors,
        )

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Handle credentials step."""
        return await self._async_step_reauth("credentials", user_input)

    async def async_step_upgrade(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Handle upgrade step."""
        return await self._async_step_reauth("upgrade", user_input)

    def _async_auto_register_default(self, data: dict[str, Any] | None) -> bool:
        """Determine the auto register default."""
        if data and CONF_AUTO_REGISTER_RESOURCES in data:
            return data[CONF_AUTO_REGISTER_RESOURCES]
        if options := self.context.get("options"):
            return options.get(CONF_AUTO_REGISTER_RESOURCES, False)
        return False

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow handler for this config entry."""
        return ScryptedOptionsFlowHandler()


class ScryptedOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle Scrypted options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Initialize the options flow."""
        return await self.async_step_general(user_input)

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Handle general options."""
        if user_input is not None:
            data = {
                **self.config_entry.options,
                CONF_AUTO_REGISTER_RESOURCES: user_input[CONF_AUTO_REGISTER_RESOURCES],
                CONF_SCRYPTED_NVR: user_input[CONF_SCRYPTED_NVR],
                CONF_ENABLE_ENTITIES: user_input[CONF_ENABLE_ENTITIES],
                CONF_DEVICE_TYPES: user_input[CONF_DEVICE_TYPES],
                CONF_EXCLUDED_PLUGINS: user_input[CONF_EXCLUDED_PLUGINS],
            }
            return self.async_create_entry(data=data)

        current_auto = self.config_entry.options.get(CONF_AUTO_REGISTER_RESOURCES)
        if current_auto is None:
            current_auto = self.config_entry.data.get(
                CONF_AUTO_REGISTER_RESOURCES, False
            )

        current_nvr = self.config_entry.options.get(CONF_SCRYPTED_NVR)
        if current_nvr is None:
            current_nvr = self.config_entry.data.get(CONF_SCRYPTED_NVR, False)

        current_entities = self.config_entry.options.get(CONF_ENABLE_ENTITIES, True)
        current_types = self.config_entry.options.get(
            CONF_DEVICE_TYPES, DEFAULT_DEVICE_TYPES
        )
        current_plugins = self.config_entry.options.get(CONF_EXCLUDED_PLUGINS, [])

        return self.async_show_form(
            step_id="general",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_AUTO_REGISTER_RESOURCES, default=current_auto
                    ): bool,
                    vol.Required(CONF_SCRYPTED_NVR, default=current_nvr): bool,
                    vol.Required(CONF_ENABLE_ENTITIES, default=current_entities): bool,
                    vol.Required(
                        CONF_DEVICE_TYPES, default=current_types
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=DEVICE_TYPE_OPTIONS,
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_EXCLUDED_PLUGINS, default=current_plugins
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=_plugin_options(self.config_entry, current_plugins),
                            multiple=True,
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )
