"""Upload archive packages to Cloudflare R2 over SigV4 and hand out presigned links."""

import hashlib
import hmac
import http.client
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

ALGORITHM = "AWS4-HMAC-SHA256"
REGION = "auto"
SERVICE = "s3"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
MAX_PRESIGN = 604800


class PublishError(RuntimeError):
    """An R2 request failed; the message never carries the secret key."""


@dataclass(frozen=True)
class R2Config:
    account_id: str
    bucket: str
    access_key: str
    secret_key: str
    prefix: str = "packages/"
    endpoint: str = ""

    def resolved_endpoint(self):
        return self.endpoint or f"https://{self.account_id}.r2.cloudflarestorage.com"


def _signing_key(secret_key, date):
    key = f"AWS4{secret_key}".encode()
    for part in (date, REGION, SERVICE, "aws4_request"):
        key = hmac.new(key, part.encode("utf-8"), hashlib.sha256).digest()
    return key


def _signature(config, amz_date, canonical):
    """Return the credential scope and the hex signature of one canonical request."""
    date = amz_date[:8]
    scope = f"{date}/{REGION}/{SERVICE}/aws4_request"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    string_to_sign = f"{ALGORITHM}\n{amz_date}\n{scope}\n{digest}"
    signature = hmac.new(
        _signing_key(config.secret_key, date), string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return scope, signature


def _target(config, key):
    parts = urlsplit(config.resolved_endpoint())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise PublishError(f"R2 endpoint must be an http(s) URL: {config.resolved_endpoint()}")
    path = f"{parts.path.rstrip('/')}/{quote(config.bucket, safe='')}/{quote(key, safe='/')}"
    return parts.scheme, parts.netloc, path


def _query_text(pairs):
    encoded = sorted((quote(name, safe=""), quote(value, safe="")) for name, value in pairs)
    return "&".join(f"{name}={value}" for name, value in encoded)


def _file_digest(source):
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def put_file(config, source, key, timeout=300.0):
    """Upload one file with a single signed PUT and report what landed in the bucket."""
    source = Path(source)
    size = source.stat().st_size
    payload_hash = _file_digest(source)
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    scheme, host, path = _target(config, key)
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical = "\n".join(
        [
            "PUT",
            path,
            "",
            f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n",
            signed_headers,
            payload_hash,
        ]
    )
    scope, signature = _signature(config, amz_date, canonical)
    headers = {
        "Host": host,
        "Content-Length": str(size),
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            f"{ALGORITHM} Credential={config.access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    connection_class = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = connection_class(host, timeout=timeout)
    try:
        with source.open("rb") as stream:
            connection.request("PUT", path, body=stream, headers=headers)
            response = connection.getresponse()
            status = response.status
            body = response.read(4096).decode("utf-8", "replace")
            etag = (response.getheader("ETag") or "").strip('"')
    except (BrokenPipeError, ConnectionResetError) as error:
        raise PublishError(
            f"R2 PUT {key} failed: the bucket closed the connection before reading the {size} byte "
            f"body ({error}); the access key likely may not write to {config.bucket}"
        ) from None
    except OSError as error:
        raise PublishError(f"R2 PUT {key} failed: {error}") from None
    finally:
        connection.close()
    if status >= 400:
        raise PublishError(f"R2 PUT {key} failed with HTTP {status}: {body[:200]}")
    return {"key": key, "bytes": size, "sha256": payload_hash, "etag": etag}


def presign_get(config, key, expires=604800):
    """Return a SigV4 query-string URL valid for at most seven days."""
    expires = max(1, min(int(expires), MAX_PRESIGN))
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    date = amz_date[:8]
    scope = f"{date}/{REGION}/{SERVICE}/aws4_request"
    params = {
        "X-Amz-Algorithm": ALGORITHM,
        "X-Amz-Credential": f"{config.access_key}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }
    scheme, host, path = _target(config, key)
    query = _query_text(params.items())
    canonical = "\n".join(
        [
            "GET",
            path,
            query,
            f"host:{host}\n",
            "host",
            UNSIGNED_PAYLOAD,
        ]
    )
    _, signature = _signature(config, amz_date, canonical)
    return f"{scheme}://{host}{path}?{query}&X-Amz-Signature={signature}"


def publish_package(settings, path):
    """Upload a package when R2 is configured and return a presigned download URL."""
    config = settings.r2
    if config is None:
        return None
    path = Path(path)
    key = f"{config.prefix}{path.name}"
    put_file(config, path, key)
    return presign_get(config, key, settings.package_ttl_hours * 3600)
