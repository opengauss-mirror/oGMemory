"""Credential-free endpoint identifiers used to bind recovery to its configured target."""
from urllib.parse import urlsplit


def endpoint_locator(value):
    url = urlsplit(value)
    return {'scheme': url.scheme, 'host': url.hostname, 'port': url.port, 'path': url.path}


def sql_locator(value):
    from psycopg2.extensions import parse_dsn
    options = parse_dsn(value or '')
    return {key: options.get(key) for key in ('host', 'hostaddr', 'port', 'dbname', 'service')}
