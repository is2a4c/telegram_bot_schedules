#!/usr/bin/env python3
"""Ротация VLESS UUID, REALITY shortIds и XHTTP path на сервере и/или в клиенте Xray.

Запуск от root на Xray-сервере:
  python3 rotate_credentials.py --dry-run
  python3 rotate_credentials.py [--rotate-path] [--restart-service xray]

Обновление клиентского конфига на сервере бота (после ротации на сервере):
  python3 rotate_credentials.py --client-config /etc/xray/config.json \
    --uuid <UUID из вывода сервера> --short-id <shortId из вывода сервера> \
    [--path <XHTTP path из вывода сервера>]

Секреты печатаются только в stdout вызывающему администратору, не в syslog.
"""
import argparse
import datetime
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from typing import Any, Optional

DEFAULT_SERVER_CONFIG = "/usr/local/etc/xray/config.json"
DEFAULT_SERVER_SERVICE = "xray"
DEFAULT_CLIENT_SERVICE = "xray-client"


def load_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"конфиг должен быть JSON-объектом: {path}")
    return data


def rotate_xhttp_path(old_path: str) -> str:
    segments = [seg for seg in (old_path or "/").split("/") if seg]
    if segments:
        segments[-1] = secrets.token_hex(8)
    else:
        segments.append(secrets.token_hex(8))
    return "/" + "/".join(segments)


def _rotate_xhttp_settings(stream: dict[str, Any], rotate_path: bool) -> Optional[str]:
    new_path = None
    if not rotate_path or not isinstance(stream, dict):
        return None
    for key in ("xhttpSettings", "splithttpSettings"):
        settings = stream.get(key)
        if isinstance(settings, dict) and isinstance(settings.get("path"), str):
            settings["path"] = rotate_xhttp_path(settings["path"])
            new_path = settings["path"]
    return new_path


def rotate_server_config(config: dict[str, Any], rotate_path: bool = False) -> list[dict[str, Any]]:
    inbounds = [
        ib for ib in config.get("inbounds", [])
        if isinstance(ib, dict) and ib.get("protocol") == "vless"
    ]
    if not inbounds:
        raise ValueError("в конфиге сервера не найдено VLESS inbounds — файл не изменён")

    summaries = []
    for ib in inbounds:
        settings = ib.get("settings")
        ids = []
        if isinstance(settings, dict) and isinstance(settings.get("clients"), list):
            for client in settings["clients"]:
                if isinstance(client, dict):
                    client["id"] = str(uuid.uuid4())
                    ids.append(client["id"])

        stream = ib.get("streamSettings")
        short_ids: list[str] = []
        if isinstance(stream, dict):
            reality = stream.get("realitySettings")
            if isinstance(reality, dict) and isinstance(reality.get("shortIds"), list) and reality["shortIds"]:
                short_ids = [secrets.token_hex(4) for _ in reality["shortIds"]]
                reality["shortIds"] = short_ids
        new_path = _rotate_xhttp_settings(stream if isinstance(stream, dict) else {}, rotate_path)
        summaries.append({"tag": ib.get("tag", ""), "ids": ids, "short_ids": short_ids, "path": new_path})
    return summaries


def _set_xhttp_path(stream: dict[str, Any], path: str) -> None:
    changed = False
    for key in ("xhttpSettings", "splithttpSettings"):
        settings = stream.get(key)
        if isinstance(settings, dict):
            settings["path"] = path
            changed = True
    if not changed:
        raise ValueError("в клиентском конфиге нет xhttpSettings/splithttpSettings для --path")


def rotate_client_config(
    config: dict[str, Any],
    rotate_path: bool = False,
    short_id: Optional[str] = None,
    client_uuid: Optional[str] = None,
    path: Optional[str] = None,
) -> list[dict[str, Any]]:
    outbounds = [
        ob for ob in config.get("outbounds", [])
        if isinstance(ob, dict) and ob.get("protocol") == "vless"
    ]
    if not outbounds:
        raise ValueError("в клиентском конфиге не найдено VLESS outbounds — файл не изменён")

    summaries = []
    for ob in outbounds:
        settings = ob.get("settings")
        ids = []
        addresses = []
        if isinstance(settings, dict) and isinstance(settings.get("vnext"), list):
            for vnext in settings["vnext"]:
                if not isinstance(vnext, dict):
                    continue
                addresses.append(f"{vnext.get('address', '?')}:{vnext.get('port', '?')}")
                if isinstance(vnext.get("users"), list):
                    for user in vnext["users"]:
                        if isinstance(user, dict):
                            user["id"] = client_uuid or str(uuid.uuid4())
                            ids.append(user["id"])

        stream = ob.get("streamSettings")
        stream_dict = stream if isinstance(stream, dict) else {}
        new_short_id = None
        reality = stream_dict.get("realitySettings")
        if isinstance(reality, dict):
            new_short_id = short_id or secrets.token_hex(4)
            reality["shortId"] = new_short_id
        new_path = _rotate_xhttp_settings(stream_dict, rotate_path)
        if path is not None:
            _set_xhttp_path(stream_dict, path)
            new_path = path
        summaries.append({
            "addresses": addresses,
            "ids": ids,
            "short_id": new_short_id,
            "short_id_auto": short_id is None,
            "path": new_path,
        })
    return summaries


def find_xray() -> str:
    binary = shutil.which("xray")
    if not binary and os.path.isfile("/usr/local/bin/xray") and os.access("/usr/local/bin/xray", os.X_OK):
        binary = "/usr/local/bin/xray"
    if not binary:
        raise RuntimeError("бинарник xray не найден в PATH и в /usr/local/bin/xray")
    return binary


def _write_temp_json(data: dict[str, Any], directory: str, mode: int) -> str:
    fd, tmp_path = tempfile.mkstemp(prefix=".xray-cfg-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path


def validate_config(config: dict[str, Any], directory: str) -> None:
    binary = find_xray()
    tmp_path = _write_temp_json(config, directory, 0o600)
    try:
        proc = subprocess.run(
            [binary, "run", "-test", "-c", tmp_path],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"проверка конфига xray не прошла: {detail}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def backup_file(config_path: str) -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = f"{config_path}.bak-{stamp}"
    counter = 1
    while os.path.exists(candidate):
        candidate = f"{config_path}.bak-{stamp}.{counter}"
        counter += 1

    fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out, open(config_path, "rb") as src:
        shutil.copyfileobj(src, out)
    os.chmod(candidate, 0o600)
    return candidate


def apply_config(config_path: str, config: dict[str, Any]) -> str:
    st = os.stat(config_path)
    directory = os.path.dirname(os.path.abspath(config_path))
    backup = backup_file(config_path)
    tmp_path = _write_temp_json(config, directory, stat.S_IMODE(st.st_mode))
    try:
        try:
            os.chown(tmp_path, st.st_uid, st.st_gid)
        except PermissionError:
            pass
        os.replace(tmp_path, config_path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
    return backup


def print_server_summary(summaries: list[dict[str, Any]], dry_run: bool) -> None:
    for item in summaries:
        print(f"inbound {item['tag'] or '(без тега)'}:")
        for uid in item["ids"]:
            print(f"  новый UUID: {uid}")
        if item["short_ids"]:
            print(f"  новые shortIds: {', '.join(item['short_ids'])}")
        if item["path"]:
            print(f"  новый XHTTP path: {item['path']}")
    if dry_run:
        print("DRY-RUN: изменения НЕ записаны, сервис не перезапускался (новые UUID выше только для проверки формата).")


def print_client_summary(summaries: list[dict[str, Any]], dry_run: bool) -> None:
    for item in summaries:
        print(f"outbound {', '.join(item['addresses']) or '(без адреса)'}:")
        for uid in item["ids"]:
            print(f"  новый UUID клиента: {uid}")
        if item["short_id"]:
            print(f"  новый shortId клиента: {item['short_id']}")
            if item.get("short_id_auto"):
                print("  ВНИМАНИЕ: shortId сгенерирован локально — задайте --short-id из shortIds сервера.")
        if item["path"]:
            print(f"  новый XHTTP path: {item['path']}")
    if dry_run:
        print("DRY-RUN: клиентский конфиг НЕ изменён, сервис не перезапускался.")


def restart_services(services: list[str]) -> None:
    for service in services:
        proc = subprocess.run(["systemctl", "restart", service], capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"не удалось перезапустить {service}: {(proc.stderr or '').strip()}")
        check = subprocess.run(["systemctl", "is-active", service], capture_output=True, text=True)
        if check.returncode != 0 or check.stdout.strip() != "active":
            raise RuntimeError(f"сервис {service} после перезапуска не active ({check.stdout.strip()})")
        print(f"сервис {service} перезапущен и active")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ротация VLESS UUID и REALITY shortIds без потери остальных настроек")
    parser.add_argument("--config", default=None,
                        help=f"путь к серверному конфигу Xray (по умолчанию {DEFAULT_SERVER_CONFIG})")
    parser.add_argument("--client-config", default=None,
                        help="путь к клиентскому конфигу Xray (например /etc/xray/config.json на сервере бота)")
    parser.add_argument("--rotate-path", action="store_true",
                        help="также заменить последний сегмент XHTTP path (иначе path не меняется)")
    parser.add_argument("--short-id", default=None,
                        help="shortId для клиентского конфига (передайте одно из значений новых shortIds сервера)")
    parser.add_argument("--uuid", dest="client_uuid", default=None,
                        help="точный UUID пользователя в клиентском конфиге (из вывода сервера); по умолчанию новый")
    parser.add_argument("--path", default=None,
                        help="точный XHTTP path в клиентском конфиге (новый path из вывода сервера)")
    parser.add_argument(
        "--restart-service", default=None,
        help=f"имя systemd-юнита для перезапуска (по умолчанию {DEFAULT_SERVER_SERVICE} / {DEFAULT_CLIENT_SERVICE})",
    )
    parser.add_argument("--no-restart", action="store_true", help="записать конфиг, но не перезапускать systemd-сервис")
    parser.add_argument("--dry-run", action="store_true", help="проверить конфиг и показать план, ничего не записывая")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    server_explicit = args.config is not None
    server_path = args.config or DEFAULT_SERVER_CONFIG
    if not os.path.isfile(server_path):
        if args.client_config and not server_explicit:
            server_path = ""
        else:
            print(f"ОШИБКА: серверный конфиг не найден: {server_path}", file=sys.stderr)
            return 1
    if not server_path and not args.client_config:
        print("ОШИБКА: не задан ни один существующий конфиг для ротации", file=sys.stderr)
        return 1

    try:
        jobs: list[tuple[str, dict[str, Any], list[dict[str, Any]], str]] = []
        services: list[str] = []
        if server_path:
            server_cfg = load_json(server_path)
            server_summary = rotate_server_config(server_cfg, args.rotate_path)
            jobs.append((server_path, server_cfg, server_summary, "server"))
            services.append(args.restart_service or DEFAULT_SERVER_SERVICE)
        if args.client_config:
            if args.client_uuid:
                uuid.UUID(args.client_uuid)
            client_cfg = load_json(args.client_config)
            client_summary = rotate_client_config(
                client_cfg, args.rotate_path, args.short_id, args.client_uuid, args.path
            )
            jobs.append((args.client_config, client_cfg, client_summary, "client"))
            client_service = args.restart_service or DEFAULT_CLIENT_SERVICE
            if client_service not in services:
                services.append(client_service)
    except (OSError, ValueError) as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1

    try:
        for path, cfg, _summary, _kind in jobs:
            validate_config(cfg, os.path.dirname(os.path.abspath(path)))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ОШИБКА проверки конфига xray (файлы не изменены): {exc}", file=sys.stderr)
        return 1

    backups = []
    try:
        for path, cfg, _summary, _kind in jobs:
            if not args.dry_run:
                backups.append((path, apply_config(path, cfg)))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ОШИБКА записи конфига: {exc}", file=sys.stderr)
        return 1

    for path, _cfg, summary, kind in jobs:
        if kind == "server":
            print(f"Серверный конфиг: {path}")
            print_server_summary(summary, args.dry_run)
        else:
            print(f"Клиентский конфиг: {path}")
            print_client_summary(summary, args.dry_run)
    for path, backup in backups:
        print(f"бэкап сохранён (0600): {path} -> {backup}")

    if not args.no_restart and not args.dry_run:
        try:
            restart_services(services)
        except (RuntimeError, subprocess.SubprocessError) as exc:
            print(f"ОШИБКА перезапуска: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
