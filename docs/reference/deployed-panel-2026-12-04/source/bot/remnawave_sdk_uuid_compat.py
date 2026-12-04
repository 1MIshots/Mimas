"""
Remnawave SDK / panel compat (2.7.x … remnawave-api 3.2.x, RM-Only 1.4).

Панель 3.2 + SDK: ответы пользователя часто без поля ``uuid`` (есть ``vless_uuid`` / ``id``).
Старый код и CreateUserResponseDto ждут ``uuid`` → ValidationError / grant None.

Soft-no-op при другой форме SDK — Partner API всё равно стартует.
"""
from __future__ import annotations

from typing import Any, Optional


def _inject_uuid_into_mapping(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    if data.get("uuid") is not None and str(data.get("uuid")).strip():
        return data
    vless = (
        data.get("vlessUuid")
        or data.get("vless_uuid")
        or data.get("userUuid")
        or data.get("user_uuid")
    )
    if vless is None or not str(vless).strip():
        return data
    out = dict(data)
    out["uuid"] = vless
    return out


def _inject_hwid_device_mapping(data: Any) -> Any:
    """Panel often omits ``userUuid`` / dates on HWID devices → SDK ValidationError."""
    if not isinstance(data, dict):
        return data
    out = dict(data)
    uu = out.get("user_uuid") or out.get("userUuid")
    if uu is None or not str(uu).strip():
        uu = "00000000-0000-4000-8000-000000000000"
    # SDK 2.7 aliases: validation expects camelCase ``userUuid`` in the payload.
    out["userUuid"] = str(uu).strip()
    out["user_uuid"] = str(uu).strip()
    created = out.get("created_at") or out.get("createdAt")
    updated = (
        out.get("updated_at")
        or out.get("updatedAt")
        or out.get("access_time")
        or created
    )
    if not created:
        created = "1970-01-01T00:00:00.000Z"
    if not updated:
        updated = created
    out["created_at"] = created
    out["createdAt"] = created
    out["updated_at"] = updated
    out["updatedAt"] = updated
    return out


def _inject_hwid_list_mapping(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    devices = data.get("devices")
    if not isinstance(devices, list):
        return data
    out = dict(data)
    out["devices"] = [_inject_hwid_device_mapping(d) for d in devices]
    return out


def _ensure_dict_uuid(d: dict) -> dict:
    if not isinstance(d, dict):
        return d
    if d.get("uuid"):
        return d
    v = (
        d.get("vless_uuid")
        or d.get("vlessUuid")
        or d.get("user_uuid")
        or d.get("userUuid")
    )
    if v:
        out = dict(d)
        out["uuid"] = str(v).strip()
        return out
    return d


def _patch_model_validate(cls: Any, cls_name: str) -> None:
    if cls is None or getattr(cls, "_tochka_uuid_compat", False):
        return
    orig = getattr(cls, "model_validate", None)
    if not callable(orig):
        return

    # Unwrap classmethod to underlying function when possible
    orig_func = getattr(orig, "__func__", orig)

    @classmethod  # type: ignore[misc]
    def model_validate(cls_, obj, *args, **kwargs):  # noqa: N805
        return orig_func(cls_, _inject_uuid_into_mapping(obj), *args, **kwargs)

    try:
        cls.model_validate = model_validate  # type: ignore[method-assign]
        cls._tochka_uuid_compat = True  # type: ignore[attr-defined]
        print(f"[remnawave_sdk_uuid_compat] model_validate patched on {cls_name}", flush=True)
    except Exception as e:
        print(f"[remnawave_sdk_uuid_compat] skip {cls_name}: {e!r}", flush=True)


def apply_compat(manager: Optional[Any] = None) -> None:
    try:
        import remnawave.models as models  # type: ignore
    except Exception:
        return

    # Alias request DTOs if older bot code expects BodyDto names
    if not hasattr(models, "CreateUserBodyDto") and hasattr(models, "CreateUserRequestDto"):
        models.CreateUserBodyDto = models.CreateUserRequestDto  # type: ignore[attr-defined]
    if not hasattr(models, "UpdateUserBodyDto") and hasattr(models, "UpdateUserRequestDto"):
        models.UpdateUserBodyDto = models.UpdateUserRequestDto  # type: ignore[attr-defined]

    for cls_name in (
        "CreateUserResponseDto",
        "UserResponseDto",
        "UpdateUserResponseDto",
        "UserDto",
        "BaseUserDto",
    ):
        _patch_model_validate(getattr(models, cls_name, None), cls_name)

    # HWID list: panel devices without user_uuid / dates break SDK 2.7+ parse.
    hwid_dev = getattr(models, "HwidUserDeviceDto", None)
    if hwid_dev is not None and not getattr(hwid_dev, "_tochka_hwid_compat", False):
        orig = getattr(hwid_dev, "model_validate", None)
        orig_func = getattr(orig, "__func__", orig) if callable(orig) else None
        if callable(orig_func):

            @classmethod  # type: ignore[misc]
            def _hv(cls_, obj, *args, **kwargs):  # noqa: N805
                return orig_func(cls_, _inject_hwid_device_mapping(obj), *args, **kwargs)

            try:
                hwid_dev.model_validate = _hv  # type: ignore[method-assign]
                hwid_dev._tochka_hwid_compat = True  # type: ignore[attr-defined]
                print("[remnawave_sdk_uuid_compat] HwidUserDeviceDto patched", flush=True)
            except Exception as e:
                print(f"[remnawave_sdk_uuid_compat] HwidUserDeviceDto skip: {e!r}", flush=True)

    hwid_list = getattr(models, "GetUserHwidDevicesResponseDto", None)
    if hwid_list is not None and not getattr(hwid_list, "_tochka_hwid_compat", False):
        orig = getattr(hwid_list, "model_validate", None)
        orig_func = getattr(orig, "__func__", orig) if callable(orig) else None
        if callable(orig_func):

            @classmethod  # type: ignore[misc]
            def _hl(cls_, obj, *args, **kwargs):  # noqa: N805
                return orig_func(cls_, _inject_hwid_list_mapping(obj), *args, **kwargs)

            try:
                hwid_list.model_validate = _hl  # type: ignore[method-assign]
                hwid_list._tochka_hwid_compat = True  # type: ignore[attr-defined]
                print(
                    "[remnawave_sdk_uuid_compat] GetUserHwidDevicesResponseDto patched",
                    flush=True,
                )
            except Exception as e:
                print(
                    f"[remnawave_sdk_uuid_compat] GetUserHwidDevicesResponseDto skip: {e!r}",
                    flush=True,
                )

    if manager is None:
        return

    create = getattr(manager, "create_user", None)
    if not callable(create) or getattr(create, "_tochka_uuid_compat", False):
        return

    async def _create_wrapped(*args, **kwargs):
        result = await create(*args, **kwargs)
        if isinstance(result, dict):
            return _ensure_dict_uuid(result)
        return result

    _create_wrapped._tochka_uuid_compat = True  # type: ignore[attr-defined]
    try:
        manager.create_user = _create_wrapped  # type: ignore[method-assign]
        print("[remnawave_sdk_uuid_compat] manager.create_user wrapped", flush=True)
    except Exception as e:
        print(f"[remnawave_sdk_uuid_compat] create_user wrap failed: {e!r}", flush=True)
