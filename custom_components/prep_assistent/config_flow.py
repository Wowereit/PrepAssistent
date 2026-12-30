"""Config- und Options-Flow für PrepAssistent."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, selector

from .const import (
    CONF_EXTERNAL_TODO_AUTO_SYNC,
    CONF_EXTERNAL_TODO_ENTITY,
    CONF_HOUSEHOLD_PERSONS,
    CONF_KCAL_PER_DAY,
    CONF_NOTIFY_SERVICE,
    CONF_NOTIFY_TIME,
    CONF_PERSISTENT_NOTIFICATION,
    CONF_WARNING_DAYS,
    CONF_WATER_PER_DAY,
    DEFAULT_EXTERNAL_TODO_AUTO_SYNC,
    DEFAULT_HOUSEHOLD_PERSONS,
    DEFAULT_KCAL_PER_DAY,
    DEFAULT_NOTIFY_TIME,
    DEFAULT_PERSISTENT_NOTIFICATION,
    DEFAULT_WARNING_DAYS,
    DEFAULT_WATER_PER_DAY,
    DOMAIN,
)


def _box(minimum: float, maximum: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=minimum, max=maximum, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _own_todo_entities(hass: HomeAssistant | None, entry_id: str | None = None) -> list[str]:
    """Ermittelt eigene To-do-Entitäten, damit sie im Flow ausgeschlossen werden."""
    ids = {"todo.prepassistent_shopping_list"}
    if hass is not None:
        registry = er.async_get(hass)
        for reg_entry in registry.entities.values():
            if reg_entry.domain != "todo" and not reg_entry.entity_id.startswith("todo."):
                continue
            if (entry_id and reg_entry.config_entry_id == entry_id) or reg_entry.platform == DOMAIN:
                ids.add(reg_entry.entity_id)
    return sorted(ids)


def _options_schema(
    options: dict[str, Any], exclude_entities: list[str] | None = None
) -> vol.Schema:
    external_todo = (options.get(CONF_EXTERNAL_TODO_ENTITY) or "").strip()
    external_todo_marker = (
        vol.Optional(CONF_EXTERNAL_TODO_ENTITY, description={"suggested_value": external_todo})
        if external_todo
        else vol.Optional(CONF_EXTERNAL_TODO_ENTITY)
    )
    return vol.Schema(
        {
            vol.Required(
                CONF_WARNING_DAYS, default=options.get(CONF_WARNING_DAYS, DEFAULT_WARNING_DAYS)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=365, step=1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_NOTIFY_TIME, default=options.get(CONF_NOTIFY_TIME, DEFAULT_NOTIFY_TIME)
            ): selector.TimeSelector(),
            vol.Required(
                CONF_PERSISTENT_NOTIFICATION,
                default=options.get(CONF_PERSISTENT_NOTIFICATION, DEFAULT_PERSISTENT_NOTIFICATION),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_NOTIFY_SERVICE,
                description={"suggested_value": options.get(CONF_NOTIFY_SERVICE)},
            ): selector.TextSelector(),
            vol.Required(
                CONF_HOUSEHOLD_PERSONS,
                default=options.get(CONF_HOUSEHOLD_PERSONS, DEFAULT_HOUSEHOLD_PERSONS),
            ): _box(1, 100, 1),
            vol.Required(
                CONF_KCAL_PER_DAY, default=options.get(CONF_KCAL_PER_DAY, DEFAULT_KCAL_PER_DAY)
            ): _box(500, 6000, 50, "kcal"),
            vol.Required(
                CONF_WATER_PER_DAY, default=options.get(CONF_WATER_PER_DAY, DEFAULT_WATER_PER_DAY)
            ): _box(0.5, 10, 0.1, "l"),
            external_todo_marker: selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="todo",
                    exclude_entities=exclude_entities or ["todo.prepassistent_shopping_list"],
                )
            ),
            vol.Optional(
                CONF_EXTERNAL_TODO_AUTO_SYNC,
                default=options.get(CONF_EXTERNAL_TODO_AUTO_SYNC, DEFAULT_EXTERNAL_TODO_AUTO_SYNC),
            ): selector.BooleanSelector(),
        }
    )


def _normalize(user_input: dict[str, Any]) -> dict[str, Any]:
    raw_todo = (user_input.get(CONF_EXTERNAL_TODO_ENTITY) or "").strip().lower()
    return {
        **user_input,
        CONF_WARNING_DAYS: int(user_input[CONF_WARNING_DAYS]),
        CONF_NOTIFY_SERVICE: (user_input.get(CONF_NOTIFY_SERVICE) or "").strip(),
        CONF_HOUSEHOLD_PERSONS: int(user_input[CONF_HOUSEHOLD_PERSONS]),
        CONF_KCAL_PER_DAY: int(user_input[CONF_KCAL_PER_DAY]),
        CONF_WATER_PER_DAY: float(user_input[CONF_WATER_PER_DAY]),
        CONF_EXTERNAL_TODO_ENTITY: raw_todo or None,
        CONF_EXTERNAL_TODO_AUTO_SYNC: bool(
            user_input.get(CONF_EXTERNAL_TODO_AUTO_SYNC, DEFAULT_EXTERNAL_TODO_AUTO_SYNC)
        ),
    }


def _validate_options(
    hass: HomeAssistant | None, user_input: dict[str, Any], entry_id: str | None = None
) -> dict[str, str]:
    errors: dict[str, str] = {}
    raw_todo = (user_input.get(CONF_EXTERNAL_TODO_ENTITY) or "").strip().lower()
    if raw_todo:
        if not raw_todo.startswith("todo."):
            errors[CONF_EXTERNAL_TODO_ENTITY] = "invalid_external_todo"
        elif raw_todo in _own_todo_entities(hass, entry_id):
            errors[CONF_EXTERNAL_TODO_ENTITY] = "external_todo_self"
    return errors


class PrepConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_options(self.hass, user_input)
            if not errors:
                return self.async_create_entry(
                    title="PrepAssistent", data={}, options=_normalize(user_input)
                )
        return self.async_show_form(
            step_id="user",
            data_schema=_options_schema(
                user_input or {}, exclude_entities=_own_todo_entities(self.hass)
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> OptionsFlow:
        return PrepOptionsFlow()


class PrepOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_options(self.hass, user_input, self.config_entry.entry_id)
            if not errors:
                return self.async_create_entry(data=_normalize(user_input))
        return self.async_show_form(
            step_id="init",
            data_schema=_options_schema(
                user_input if user_input is not None else dict(self.config_entry.options),
                exclude_entities=_own_todo_entities(self.hass, self.config_entry.entry_id),
            ),
            errors=errors,
        )
