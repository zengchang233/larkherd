"""Is the outside network really up?

With a TUN + fake-ip proxy, DNS always resolves and TCP always connects, so neither proves anything. Only a real
HTTPS exchange counts: any HTTP status from the host (even 401/404) means the request went through.
"""
import ssl
import urllib.error
import urllib.request


def reachable(url: str, timeout: float = 8.0, opener=urllib.request.urlopen) -> bool:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "lark-cc-bridge-netcheck"})
    try:
        with opener(req, timeout=timeout, context=ssl.create_default_context()):
            return True
    except urllib.error.HTTPError:
        return True  # the server answered
    except (urllib.error.URLError, OSError, ValueError):
        return False


def api_reachable() -> bool:
    return reachable("https://api.anthropic.com/")


LARK_HOSTS = {"lark": "https://open.larksuite.com", "feishu": "https://open.feishu.cn"}


def lark_host() -> str:
    """Lark (international) or Feishu, from config.LARK_BRAND; default lark."""
    try:
        import common
        brand = str(common.setting("LARK_BRAND", "lark") or "lark").lower()
    except Exception:
        brand = "lark"
    return LARK_HOSTS.get(brand, LARK_HOSTS["lark"])


def lark_reachable() -> bool:
    return reachable(lark_host() + "/")
