# SPDX-FileCopyrightText: 2025 Max Mehl <https://mehl.mx>
#
# SPDX-License-Identifier: Apache-2.0

"""Flask app and CLI for CastMail2List."""

import argparse
import logging
from datetime import UTC, datetime
from logging.config import dictConfig
from pathlib import Path
from shutil import copy2

from flask import Flask, Response
from flask_babel import Babel
from flask_login import LoginManager
from flask_migrate import Migrate, check, downgrade, migrate, upgrade
from flask_wtf import CSRFProtect
from sqlalchemy.exc import OperationalError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash

from . import __version__
from .config import AppConfig
from .db_cleanup import purge_logs, purge_raw, vacuum_db
from .extensions import limiter
from .imap_worker import (
    cleanup_sent_emails,
    initialize_imap_polling,
)
from .models import AlembicVersion, User, db
from .seeder import seed_database
from .utils import (
    compile_scss_on_startup,
    get_app_bin_dir,
    get_list_by_id,
    get_list_recipients_recursive,
    get_user_config_path,
    get_version_info,
    is_email_a_list,
    redact,
    time_ago,
)
from .views.api import api1
from .views.auth import auth
from .views.errors import register_error_handlers
from .views.general import general
from .views.lists import lists
from .views.logs import logs
from .views.messages import messages
from .views.subscribers import subscribers

SCSS_FILES = [("static/scss/main.scss", "static/css/main.scss.css")]


def configure_logging(debug: bool) -> None:
    """Configure logging."""
    dictConfig(
        {
            "version": 1,
            "formatters": {
                "default": {
                    "format": "[%(asctime)s] %(levelname)s in %(module)s: %(message)s",
                }
            },
            "handlers": {
                "wsgi": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://flask.logging.wsgi_errors_stream",
                    "formatter": "default",
                }
            },
            "root": {"level": "DEBUG" if debug else "INFO", "handlers": ["wsgi"]},
        }
    )


def backup_sqlite_database(config_database_uri: str) -> None:
    """Backup the existing database file if it's SQLite."""
    if not config_database_uri.startswith("sqlite:///"):
        logging.warning("Database is not SQLite, skipping backup")
        return

    # Get the absolute SQLite database file path
    db_path = Path(config_database_uri.replace("sqlite:///", ""))
    if not db_path.is_absolute():
        app_path = Path(__file__).parent.resolve()
        db_path = (app_path / db_path).resolve()

    # Create backup file path with timestamp
    date = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
    backup_path = f"{db_path}.backup-{date}"

    # Copy database file to backup location
    try:
        copy2(db_path, backup_path)
        logging.info("Database backed up to %s", backup_path)
    except FileNotFoundError:
        logging.warning("Database file not found, skipping backup")


def create_app(  # noqa: PLR0915
    config_overrides: dict | None = None,
    yaml_config_path: str | None = None,
    one_off_call: bool = False,
    debug: bool = False,
    dry: bool = False,
) -> Flask:
    """Create Flask app.

    Args:
        config_overrides (dict): optional dict to update app.config before DB init (e.g. for tests)
        yaml_config_path (str): optional path to YAML configuration file
        one_off_call (bool): if True, indicates this is a one-off call (e.g. for CLI commands)
        debug (bool): if True, enable debug mode
        dry (bool): if True, enable dry mode (no changes to emails or DB)

    Returns:
        Flask: the Flask application
    """
    app = Flask(__name__)
    logging.debug("Executable bin path: %s", get_app_bin_dir())

    # Load config from YAML, if provided
    appconfig = AppConfig.from_yaml_and_env(yaml_config_path) if yaml_config_path else AppConfig()

    app.config.from_object(appconfig)

    # Enable debug mode if requested
    app.debug = debug
    app.config["DEBUG"] = debug

    # Enable dry mode if requested
    app.config["DRY"] = dry
    if dry:
        logging.warning("Running in DRY mode: no changes to emails or database will be made.")

    # apply overrides early so DB and other setup use them
    if config_overrides:
        app.config.update(config_overrides)

    # Fail fast if SECRET_KEY is not set — an empty key makes sessions and CSRF trivially forgeable
    if not app.config.get("TESTING") and not app.config.get("SECRET_KEY"):
        msg = (
            "SECRET_KEY must be set and non-empty. "
            "Set it in your config.yaml or as the SECRET_KEY environment variable."
        )
        raise ValueError(msg)

    # Translations
    Babel(app, default_locale=app.config.get("LANGUAGE", "en"))
    logging.info("Language set to: %s", app.config.get("LANGUAGE", "en"))
    app.jinja_env.globals["current_language"] = app.config.get("LANGUAGE", "en")

    # Database
    # default to SQLite in config dir if no DATABASE_URI set
    if not app.config.get("DATABASE_URI"):
        app.config["DATABASE_URI"] = "sqlite:///" + get_user_config_path(file="castmail2list.db")
    app.config["SQLALCHEMY_DATABASE_URI"] = app.config["DATABASE_URI"]
    logging.info("Using database at %s", app.config["SQLALCHEMY_DATABASE_URI"])
    # Initialize the database
    migrations_dir = str(Path(__file__).parent.resolve() / "migrations")
    db.init_app(app)
    Migrate(app=app, db=db, directory=migrations_dir)

    # Trust headers from reverse proxy (1 layer by default)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    # Secure session cookie config
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # Remember-me cookie must be secured explicitly — it is separate from the session cookie
        # and does not inherit SESSION_COOKIE_SAMESITE. Without this, it may default to
        # SameSite=None and be sent cross-origin, enabling CSRF against the API.
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SECURE=True,
        REMEMBER_COOKIE_SAMESITE="Lax",
    )

    # Enable CSRF protection
    csrf = CSRFProtect(app)
    # Exempt API blueprint from CSRF protection (uses API key auth instead)
    csrf.exempt(api1)

    # Configure Flask-Login
    login_manager = LoginManager()
    login_manager.login_view = "auth.login"
    login_manager.init_app(app)

    # User loader function for Flask-Login
    @login_manager.user_loader
    def load_user(user_id: str) -> User | None:
        return db.session.get(User, int(user_id))

    # Register views and routes
    app.register_blueprint(api1)
    app.register_blueprint(auth)
    app.register_blueprint(general)
    app.register_blueprint(lists)
    app.register_blueprint(logs)
    app.register_blueprint(messages)
    app.register_blueprint(subscribers)

    # Inject variables and functions into templates
    @app.context_processor
    def inject_vars() -> dict:
        return {
            "version_info": get_version_info(debug=app.debug),
        }

    # Add HTTP security headers to every response
    @app.after_request
    def set_security_headers(response: Response) -> Response:
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response

    app.jinja_env.globals.update(
        get_list_recipients_recursive=get_list_recipients_recursive,  # type: ignore[ty:invalid-argument-type]
        is_email_a_list=is_email_a_list,  # type: ignore[ty:invalid-argument-type]
        get_list_by_id=get_list_by_id,  # type: ignore[ty:invalid-argument-type]
    )
    app.jinja_env.filters["time_ago"] = time_ago

    # Register error handlers
    register_error_handlers(app)

    # ---------------
    # From here on, only for permanently running app, not one-off calls
    if one_off_call:
        return app

    # Set up rate limiting
    app.config.setdefault("RATE_LIMIT_DEFAULT", "20 per 1 minute")
    app.config.setdefault("RATE_LIMIT_API", "200 per 1 minute")
    app.config.setdefault("RATE_LIMIT_API_AUTH", "10 per minute, 30 per hour")
    app.config.setdefault("RATE_LIMIT_LOGIN", "2 per 10 seconds, 50 per hour")
    app.config.setdefault("RATELIMIT_STORAGE_URI", "memory://")
    app.config.setdefault("RATELIMIT_DEFAULT", app.config["RATE_LIMIT_DEFAULT"])
    limiter.init_app(app)

    if app.config.get("RATE_LIMIT_STORAGE_URI") == "memory://" and not app.debug:
        logging.warning(
            "Rate limiting is using in-memory storage. Limits may not work with multiple processes."
        )

    # Start background IMAP thread unless in testing
    initialize_imap_polling(app)

    # Compile SCSS files on startup
    app.config["SCSS_FILES"] = compile_scss_on_startup(scss_files=SCSS_FILES)

    # Debug logging of config (sensitive values are redacted)
    sensitive_keys = {"SECRET", "PASS", "KEY"}
    redacted_config = {
        k: redact(str(v)) if any(s in k.upper() for s in sensitive_keys) else v
        for k, v in app.config.items()
    }
    logging.debug("App configuration:\n%s", redacted_config)

    return app


def create_app_wrapper(app_config_path: str, debug: bool, dry: bool, one_off: bool) -> Flask:
    """Wrapper to create app from arguments. Both for direct Flask app and WSGI (gunicorn)."""
    # Configure logging
    configure_logging(debug)

    # Create Flask app
    return create_app(yaml_config_path=app_config_path, one_off_call=one_off, debug=debug, dry=dry)


def run_cleanup(app: Flask, target: str, older_than: str) -> None:
    """Run a --cleanup target. Must be called inside an app context.

    Args:
        app (Flask): the Flask application
        target (str): one of imap-sent, db-raw, db-logs, db-all
        older_than (str): duration string, e.g. '90days'
    """
    if target == "imap-sent":
        cleanup_sent_emails(app, older_than)
        return
    dry = bool(app.config.get("DRY", False))
    if target in ("db-raw", "db-all"):
        purge_raw(older_than, dry)
    if target in ("db-logs", "db-all"):
        purge_logs(older_than, dry)
    if not dry:
        vacuum_db()


def run_one_off_commands(app: Flask, args: argparse.Namespace) -> None:  # noqa: PLR0911, C901
    """
    Run one-off commands like DB migrations or admin user creation.

    Args:
        app (Flask): the Flask application
        args (argparse.Namespace): parsed command-line arguments
    """
    # Create admin user if requested
    if args.create_admin:
        username, password = args.create_admin
        # run inside app context to access DB
        with app.app_context():
            existing = User.query.filter_by(username=username).first()
            if existing:
                logging.error("Error: user '%s' already exists", username)
                return
            new_user = User(
                username=username, password=generate_password_hash(password), role="admin"
            )
            db.session.add(new_user)
            db.session.commit()
            print(f"Admin user '{username}' created")
        return

    # Handle DB commands if provided
    if args.db is not None:
        with app.app_context():
            if args.db == "check":
                check()
            elif args.db in ("init", "upgrade"):
                # Backup existing DB before init/upgrade
                backup_sqlite_database(config_database_uri=app.config["DATABASE_URI"])
                upgrade()
            elif args.db == "downgrade":
                backup_sqlite_database(config_database_uri=app.config["DATABASE_URI"])
                downgrade()
            else:
                logging.error("Unknown DB command: %s", args.db)
                return
            print(f"Database command '{args.db}' completed")
            return
    # Handle DB migration if requested
    if args.db_migrate:
        with app.app_context():
            backup_sqlite_database(config_database_uri=app.config["DATABASE_URI"])
            migrate(message=args.db_migrate)
            print(f"Database migration with message '{args.db_migrate}' created")
        return
    # Seed database if requested
    if args.db_seed:
        seed_database(app, seed_file=args.db_seed)
        return
    # Cleanup IMAP folders if requested
    if args.cleanup:
        if not args.older_than:
            msg = "--cleanup requires --older-than (e.g. '1day' or '3months')"
            logging.error(msg)
            return

        with app.app_context():
            run_cleanup(app, args.cleanup, args.older_than)
        return


def main() -> None:
    """Run the app."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("-H", "--host", type=str, help="Host of Flask app", default="127.0.0.1")
    parser.add_argument("-p", "--port", type=int, help="Port of Flask app", default=2278)
    parser.add_argument(
        "-c",
        "--app-config",
        type=str,
        help="Path to YAML configuration file",
        default=get_user_config_path(file="config.yaml"),
    )
    parser.add_argument(
        "--create-admin",
        nargs=2,
        metavar=("USERNAME", "PASSWORD"),
        help="Create an admin user and exit (usage: --create-admin admin secret)",
    )
    # DB Commands
    parser.add_argument(
        "--db",
        choices=["check", "upgrade", "downgrade", "init"],
        help="Database commands, e.g. for migrations",
    )
    parser.add_argument("--db-migrate", type=str, help="Run a DB migration with the given message")
    parser.add_argument(
        "--db-seed",
        type=str,
        metavar="SEED_FILE",
        help="Seed the database with a seed file and exit",
    )
    # Cleanup commands
    parser.add_argument(
        "--cleanup",
        choices=["imap-sent", "db-raw", "db-logs", "db-all"],
        metavar="TARGET",
        help=(
            "Cleanup target: 'imap-sent' (delete old sent mails on IMAP), 'db-raw' (drop raw "
            "message bodies from old DB entries), 'db-logs' (delete old logs), 'db-all' "
            "(db-raw + db-logs). DB targets VACUUM afterwards. Use with --older-than."
        ),
    )
    parser.add_argument(
        "--older-than",
        type=str,
        metavar="DURATION",
        help=(
            "Delete items older than DURATION (e.g. '7days', '3months', "
            "'24hours'). Used with --cleanup."
        ),
    )
    parser.add_argument(
        "--dry", action="store_true", help="Run in dry mode (no changes to emails or DB)"
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument(
        "--debug", action="store_true", help="Run in debug mode (may leak sensitive information)"
    )
    args = parser.parse_args()

    # Create the Flask application
    one_off = False
    if args.db or args.create_admin or args.db_seed or args.db_migrate or args.cleanup:
        # one-off call for most CLI commands
        one_off = True
    app = create_app_wrapper(
        app_config_path=args.app_config, debug=args.debug, dry=args.dry, one_off=one_off
    )

    # Run one-off commands if any
    if one_off:
        run_one_off_commands(app, args)
        return

    # Identify and abort if database seems to be empty
    with app.app_context():
        try:
            # get alembic version, first entry, version column
            alembic_version = db.session.query(AlembicVersion).first()
            logging.debug(
                "Database revision: %s", alembic_version.version_num if alembic_version else None
            )
        except OperationalError as e:
            logging.info("Database error: %s", e)
            logging.critical(
                "Database does not seem to be initialized. Run with --db init to initialize."
            )
            return

    # Run the Flask app
    app.run(
        host=args.host,
        port=args.port,
        debug=args.debug,
        extra_files=[
            bundle[0] for bundle in app.config["SCSS_FILES"]
        ],  # watch SCSS files for changes
    )


if __name__ == "__main__":
    main()
