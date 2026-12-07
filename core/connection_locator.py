"""Credential-free endpoint identifiers used to bind recovery to its configured target."""

from urllib.parse import urlsplit


def endpoint_locator(value):
    url = urlsplit(value)
    return {"scheme": url.scheme, "host": url.hostname, "port": url.port, "path": url.path}


def sql_locator(value, *, dialect=None):
    from fs.sql_adapter.driver import get_sql_driver, sql_driver_for_dsn

    if dialect == "mysql":
        driver = get_sql_driver("pymysql")
    elif dialect in {"postgresql", "postgres", "opengauss"}:
        driver = get_sql_driver("psycopg2")
    else:
        driver = sql_driver_for_dsn(value)
    return driver.connection_locator(value or "")
