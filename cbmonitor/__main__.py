"""Командная строка ЦБ-Монитора:  python -m cbmonitor <команда>"""
from __future__ import annotations

import argparse
import getpass
import logging
import sys

from sqlalchemy import func, select

from . import auth
from . import db as database
from .bootstrap import bootstrap
from .config import APP_NAME, get_settings


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_init(args: argparse.Namespace) -> int:
    settings = get_settings()
    stats = bootstrap(settings)
    print(f"База данных: {settings.db_path if not settings.database_url else settings.database_url}")
    print(f"Реестр {stats['registry_version']}: институтов новых {stats['institutions_new']}, "
          f"источников новых {stats['sources_new']}, обновлено {stats['sources_updated']}")
    if settings.demo_mode:
        print(f"Демо-режим включён, создано демо-учётных записей: {stats.get('demo_users_created', 0)}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app

    settings = get_settings()
    app = create_app(settings, scheduler=not args.no_scheduler)
    host = args.host or settings.host
    port = args.port or settings.port
    print(f"{APP_NAME}: http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    from .collector import Collector
    from .models import Source

    settings = get_settings()
    bootstrap(settings)
    source_ids = None
    if args.source:
        with database.read_session() as db:
            rows = db.execute(select(Source.id, Source.key).where(Source.key.in_(args.source))).all()
        missing = set(args.source) - {key for _, key in rows}
        if missing:
            print("Неизвестные источники: " + ", ".join(sorted(missing)), file=sys.stderr)
            return 2
        source_ids = [sid for sid, _ in rows]
    collector = Collector(settings)
    try:
        summary = collector.run_once(source_ids=source_ids, force=args.all or bool(source_ids),
                                     trigger="cli", pages=not args.no_pages)
    finally:
        collector.fetcher.close()
    print(f"Источников опрошено: {summary['sources']}  |  новые материалы: {summary['items_new']}  |  "
          f"изменённые: {summary['items_updated']}  |  копий страниц: {summary['pages_captured']}")
    print(f"  успешно {summary['ok']}, без изменений {summary['not_modified'] + summary['unchanged']}, "
          f"отклонено источником {summary['blocked']}, ошибок {summary['error']}")
    for err in summary["errors"]:
        print(f"  ! {err['source']}: {err['error']}")
    return 0


def cmd_reclassify(args: argparse.Namespace) -> int:
    from .classify import get_taxonomy
    from .evidence import SnapshotStore
    from .ingest import reclassify_all, reextract_page_texts

    settings = get_settings()
    bootstrap(settings)
    taxonomy = get_taxonomy(settings.taxonomy_path)
    with database.write_session() as db:
        pages = reextract_page_texts(db, SnapshotStore(settings.snapshots_dir)) if args.pages else {}
        stats = {**reclassify_all(db, taxonomy, settings), **pages}
        from . import audit

        audit.append(db, actor="system", role="system", action="taxonomy.reclassify", entity_type="system",
                     payload=stats)
    if args.pages:
        print(f"Копии страниц: обработано {stats['pages']}, фрагмент изменился у {stats['pages_changed']}, "
              f"файлов не найдено {stats['pages_missing']}")
    print(f"Таксономия {stats['taxonomy_version']}: материалов {stats['items']}, карточек {stats['events']}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    from . import audit
    from .evidence import SnapshotStore
    from .models import Snapshot

    settings = get_settings()
    bootstrap(settings)
    store = SnapshotStore(settings.snapshots_dir)
    bad = 0
    with database.read_session() as db:
        chain = audit.verify_chain(db)
        total = 0
        for snap in db.scalars(select(Snapshot).execution_options(yield_per=500)):
            total += 1
            check = store.verify(snap.rel_path, snap.sha256)
            if not check["ok"]:
                bad += 1
                state = "файл отсутствует" if not check["exists"] else "хеш не совпадает"
                print(f"  ! снимок №{snap.id} ({snap.rel_path}): {state}")
    print(f"Снимки: проверено {total}, нарушений {bad}")
    if chain["ok"]:
        print(f"Журнал аудита: записей {chain['count']}, цепочка цела")
    else:
        print(f"Журнал аудита: НАРУШЕНИЕ на записи №{chain['broken_at']} — {chain['reason']}")
    return 0 if chain["ok"] and not bad else 1


def cmd_user_add(args: argparse.Namespace) -> int:
    settings = get_settings()
    bootstrap(settings)
    password = getpass.getpass("Пароль: ")
    if password != getpass.getpass("Пароль ещё раз: "):
        print("Пароли не совпадают", file=sys.stderr)
        return 2
    try:
        with database.write_session() as db:
            from . import audit

            user = auth.create_user(db, args.username, args.name or args.username, args.role, password)
            audit.append(db, actor="cli", role="system", action="user.create", entity_type="user",
                         entity_id=user.id, payload={"username": user.username, "role": user.role})
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"Создан пользователь {args.username} ({auth.ROLES[args.role]})")
    return 0


def cmd_user_list(args: argparse.Namespace) -> int:
    from .models import User

    settings = get_settings()
    bootstrap(settings)
    with database.read_session() as db:
        for user in db.scalars(select(User).order_by(User.id)):
            flags = ("демо " if user.is_demo else "") + ("" if user.is_active else "отключён")
            print(f"{user.username:<20} {auth.ROLES.get(user.role, user.role):<14} {user.display_name}  {flags}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    from .models import Event, Fetch, Item, Snapshot, Source

    settings = get_settings()
    bootstrap(settings)
    with database.read_session() as db:
        def n(model) -> int:  # noqa: ANN001
            return db.scalar(select(func.count()).select_from(model)) or 0

        print(f"Источников: {n(Source)}  |  загрузок: {n(Fetch)}  |  снимков: {n(Snapshot)}")
        print(f"Материалов: {n(Item)}  |  карточек (инфоповодов): {n(Event)}")
        for level, cnt in db.execute(select(Event.priority, func.count()).group_by(Event.priority)).all():
            print(f"  приоритет {level}: {cnt}")
    return 0


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    parser = argparse.ArgumentParser(prog="python -m cbmonitor", description=f"{APP_NAME} — мониторинг публикаций центральных банков")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="запустить веб-интерфейс и фоновый сбор")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-scheduler", action="store_true", help="не запускать фоновый сбор")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("init", help="создать БД и загрузить реестр источников")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("collect", help="однократный сбор")
    p.add_argument("--source", action="append", help="ключ источника (можно несколько раз)")
    p.add_argument("--all", action="store_true", help="опросить все утверждённые источники, не дожидаясь срока")
    p.add_argument("--no-pages", action="store_true", help="не сохранять копии страниц первоисточников")
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("reclassify", help="переприменить таксономию ко всем материалам")
    p.add_argument("--pages", action="store_true",
                   help="сначала заново выделить текст из сохранённых копий страниц (после правки правила page_text)")
    p.set_defaults(func=cmd_reclassify)

    p = sub.add_parser("verify", help="проверить целостность снимков и журнала аудита")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("user-add", help="создать пользователя с паролем")
    p.add_argument("username")
    p.add_argument("--role", required=True, choices=sorted(auth.ROLES))
    p.add_argument("--name", help="отображаемое имя")
    p.set_defaults(func=cmd_user_add)

    p = sub.add_parser("user-list", help="список пользователей")
    p.set_defaults(func=cmd_user_list)

    p = sub.add_parser("stats", help="краткая статистика базы")
    p.set_defaults(func=cmd_stats)

    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
