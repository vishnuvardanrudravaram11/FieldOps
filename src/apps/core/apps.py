from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = "apps.core"
    label = "core"

    def ready(self):
        from . import (
            outbox,  # noqa: F401
            read_cache,
        )

        read_cache.install_signal_handlers()
