import argparse
from pathlib import Path

import uvicorn

from app.core.config.settings import load_settings
from app.web.api import create_app


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the local read-only Toy Harness HTTP API")
    parser.add_argument("--workspace", required=True, help="Existing directory to expose to read tools")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--offline", action="store_true", help="Use the scripted FakeProvider")
    parser.add_argument("--provider-env-file", default=None,
                        help="Managed model settings file to read and write (defaults to the project .env)")
    parser.add_argument("--database", default=None,
                        help="SQLite state file (defaults to database.path in the configuration)")
    parser.add_argument("--tool-config", default=None,
                        help="Local JSON tool configuration; Shell/HTTP stay disabled unless enabled there")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    provider_env_file = Path(args.provider_env_file).expanduser() if args.provider_env_file else None
    tool_config = Path(args.tool_config).expanduser() if args.tool_config else None
    if args.database:
        database_path = Path(args.database).expanduser()
    else:
        try:
            database_path = load_settings().database_path()
        except Exception:
            parser.error("could not resolve database.path from the configuration")
    try:
        app = create_app(args.workspace, offline=args.offline, provider_env_file=provider_env_file,
                         database_path=database_path, tool_config=tool_config)
    except (OSError, ValueError) as error:
        if tool_config is not None:
            parser.error(f"invalid --tool-config or workspace: {error}")
        parser.error("--workspace must be an existing, accessible workspace directory")
    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()