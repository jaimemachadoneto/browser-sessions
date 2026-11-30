import logging
import os

import uvicorn

from .app import App, RedactLinkTokens
from .config import Settings


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("BWS_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("uvicorn.access").addFilter(RedactLinkTokens())
    settings = Settings.from_env()
    uvicorn.run(
        App(settings),
        host=settings.host,
        port=settings.port,
        # Behind the ingress: trust its X-Forwarded-* only from these addresses.
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("BWS_FORWARDED_ALLOW_IPS", "127.0.0.1"),
        log_config=None,
    )


if __name__ == "__main__":
    main()
