"""google_client.py: an authenticated Google service for any script.

    from google_client import drive, sheets, gmail

Put an OAuth token file (authorized user JSON with a refresh token) at $BOS_SECRETS/google_token.json,
or a Workspace service account with domain-wide delegation at $BOS_SECRETS/service_account.json.
Needs: pip install google-api-python-client google-auth
"""
import bos_config as C

SCOPES = ["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/spreadsheets",
          "https://www.googleapis.com/auth/documents", "https://mail.google.com/"]


def _creds():
    sa, tok = C.SECRETS / "service_account.json", C.SECRETS / "google_token.json"
    if sa.exists():
        from google.oauth2 import service_account
        return service_account.Credentials.from_service_account_file(str(sa), scopes=SCOPES, subject=C.OWNER_EMAIL)
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    c = Credentials.from_authorized_user_file(str(tok), SCOPES)
    if not c.valid:
        c.refresh(Request())
        tok.write_text(c.to_json())
        tok.chmod(0o600)
    return c


def _svc(name, version):
    from googleapiclient.discovery import build
    return build(name, version, credentials=_creds(), cache_discovery=False)


def drive(account=None):
    return _svc("drive", "v3")


def sheets(account=None):
    return _svc("sheets", "v4")


def docs(account=None):
    return _svc("docs", "v1")


def gmail(account=None):
    return _svc("gmail", "v1")
