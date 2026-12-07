import argparse
import sys

from fastapi import HTTPException
from . import provider_store
from .rustvy import (
    DEFAULT_PROVIDER_NAME,
    DEFAULT_PROVIDER_URL,
    available,
    key_path,
    provider_config,
    provider_path,
    transport_key,
)


def install(stream, replace=False, base_url=None):
    provider_store.install_key(
        stream,
        key_path(),
        provider_path(),
        transport_key,
        provider_config,
        DEFAULT_PROVIDER_URL,
        DEFAULT_PROVIDER_NAME,
        replace=replace,
        base_url=base_url,
    )


def main():
    parser = argparse.ArgumentParser(description='Конфигурация провайдера Rustvy: install из stdin; check только GET /models')
    parser.add_argument('mode', choices=['install', 'check'])
    args = parser.parse_args()
    try:
        if args.mode == 'install':
            if sys.stdin.isatty():
                raise ValueError('Ключ принимается только защищённым потоком stdin')
            install(sys.stdin)
            print('Ключ Rustvy установлен: 0600, повторное чтение совпало')
        else:
            models = available()
            print(f'Rustvy models: {len(models)}')
    except (HTTPException, OSError, ValueError) as error:
        detail = error.detail if isinstance(error, HTTPException) else 'Установка/проверка отказана; конфигурация не подтверждена'
        print(detail, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
