# -*- coding: utf-8 -*-
"""One-shot database connectivity check invoked as a subprocess by /admin/api/test.

Environment variables:
    CHECK_TYPE=mysql     Uses MYSQL_HOST/PORT/USER/PASS/DB
    CHECK_TYPE=postgres  Uses PG_HOST/PORT/USER/PASS/DB/SSLMODE
    CHECK_TYPE=mongo     Uses MONGO_HOST/PORT/USER/PASS/DB/AUTH_SOURCE

Prints a single JSON line: {"ok": true, "detail": "..."} or {"ok": false, "error": "..."}.
"""

import json
import os
from urllib.parse import quote_plus


def check_mysql():
    import mysql.connector
    conn = mysql.connector.connect(
        host=os.environ.get("MYSQL_HOST", ""),
        port=int(os.environ.get("MYSQL_PORT", "3306")),
        user=os.environ.get("MYSQL_USER", ""),
        password=os.environ.get("MYSQL_PASS", ""),
        database=os.environ.get("MYSQL_DB", ""),
        connection_timeout=5,
        # Default to pure-Python driver for better cross-platform compatibility
        use_pure=os.environ.get("MYSQL_USE_PURE", "true").lower() != "false",
    )
    try:
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        db = cur.fetchone()[0]
        cur.close()
    finally:
        conn.close()
    return "MySQL connected (database: %s)" % db


def check_postgres():
    try:
        import psycopg
        conn = psycopg.connect(
            host=os.environ.get("PG_HOST", "127.0.0.1"),
            port=int(os.environ.get("PG_PORT", "5432")),
            user=os.environ.get("PG_USER", ""),
            password=os.environ.get("PG_PASS", ""),
            dbname=os.environ.get("PG_DB", ""),
            sslmode=os.environ.get("PG_SSLMODE", "").strip() or "prefer",
            connect_timeout=5,
            autocommit=True,
        )
    except ImportError:
        import psycopg2
        conn = psycopg2.connect(
            host=os.environ.get("PG_HOST", "127.0.0.1"),
            port=int(os.environ.get("PG_PORT", "5432")),
            user=os.environ.get("PG_USER", ""),
            password=os.environ.get("PG_PASS", ""),
            dbname=os.environ.get("PG_DB", ""),
            sslmode=os.environ.get("PG_SSLMODE", "").strip() or "prefer",
            connect_timeout=5,
        )
        conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            db = cur.fetchone()[0]
    finally:
        conn.close()
    return "PostgreSQL connected (database: %s)" % db


def check_mongo():
    from pymongo import MongoClient
    # Percent-encode user/password in case they contain special URI characters
    user = quote_plus(os.environ.get("MONGO_USER", ""))
    pw = quote_plus(os.environ.get("MONGO_PASS", ""))
    host = os.environ.get("MONGO_HOST", "")
    port = os.environ.get("MONGO_PORT", "27017")
    auth_source = os.environ.get("MONGO_AUTH_SOURCE") or "admin"
    db_name = os.environ.get("MONGO_DB", "")
    if user:
        uri = "mongodb://%s:%s@%s:%s/%s?authSource=%s" % (
            user, pw, host, port, quote_plus(db_name), quote_plus(auth_source)
        )
    else:
        uri = "mongodb://%s:%s/%s" % (host, port, quote_plus(db_name))
    client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
    try:
        client.admin.command("ping")
        names = client[db_name].list_collection_names()
    finally:
        client.close()
    return "MongoDB connected (database: %s, %d collections)" % (db_name, len(names))


def main():
    t = os.environ.get("CHECK_TYPE", "")
    try:
        if t == "mysql":
            detail = check_mysql()
        elif t == "postgres":
            detail = check_postgres()
        elif t == "mongo":
            detail = check_mongo()
        else:
            print(json.dumps({"ok": False, "error": "unknown CHECK_TYPE: %r" % t}, ensure_ascii=True))
            return
        print(json.dumps({"ok": True, "detail": detail}, ensure_ascii=True))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}, ensure_ascii=True))


if __name__ == "__main__":
    main()
