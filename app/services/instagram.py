"""Cliente da Instagram API (Graph API, login unificado).

O token vai só no header Authorization. Não entra na URL, em log nem em
exceção. Erro de rede vira mensagem genérica de propósito: o texto do httpx
pode carregar o request.

Publicar de verdade só acontece quando alguém chama `publish_*`. Testes
passam um MockTransport; nada aqui abre a rede sozinho.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

import httpx

DEFAULT_VERSION = "v21.0"
GRAPH_HOST = "https://graph.facebook.com"
_VERSION_RE = re.compile(r"^v\d+\.\d+$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
POLL_INTERVAL = 1.0
POLL_TIMEOUT = 45.0
CAROUSEL_MIN = 2
CAROUSEL_MAX = 10


class InstagramError(Exception):
    """Erro seguro para devolver ao chamador. A mensagem não traz o token."""


class InstagramNotConfigured(InstagramError):
    pass


class GraphAPIError(InstagramError):
    def __init__(self, message: str, *, http_status: int | None = None, code: int | str | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code


class GraphTimeout(InstagramError):
    pass


@dataclass(frozen=True)
class PublishingLimit:
    used: int
    total: int
    duration: int

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.used)


@dataclass(frozen=True)
class PublishResult:
    media_id: str
    permalink: str | None


def graph_version() -> str:
    version = (os.environ.get("IG_GRAPH_VERSION") or DEFAULT_VERSION).strip()
    if not _VERSION_RE.fullmatch(version):
        raise InstagramNotConfigured("IG_GRAPH_VERSION inválida (ex.: v21.0)")
    return version


def config_problem() -> str | None:
    """None se IG_ACCESS_TOKEN, IG_USER_ID e a versão estão utilizáveis.

    A mensagem cita o nome da variável, nunca o valor.
    """
    missing = []
    if not (os.environ.get("IG_ACCESS_TOKEN") or "").strip():
        missing.append("IG_ACCESS_TOKEN")
    user = (os.environ.get("IG_USER_ID") or "").strip()
    if not user:
        missing.append("IG_USER_ID")
    elif not user.isdigit():
        return "IG_USER_ID inválido"
    try:
        graph_version()
    except InstagramNotConfigured as exc:
        return str(exc)
    if missing:
        return "Faltam variáveis: " + ", ".join(missing)
    return None


def build_client() -> "InstagramClient":
    problem = config_problem()
    if problem:
        raise InstagramNotConfigured(problem)
    return InstagramClient(
        token=os.environ["IG_ACCESS_TOKEN"].strip(),
        user_id=os.environ["IG_USER_ID"].strip(),
        version=graph_version(),
    )


class InstagramClient:
    def __init__(self, *, token: str, user_id: str, version: str = DEFAULT_VERSION,
                 transport: httpx.BaseTransport | None = None,
                 poll_interval: float = POLL_INTERVAL, poll_timeout: float = POLL_TIMEOUT,
                 sleep=None, clock=None):
        if not token or not user_id or not user_id.isdigit():
            raise InstagramNotConfigured("IG_ACCESS_TOKEN ou IG_USER_ID não configurado")
        if not _VERSION_RE.fullmatch(version):
            raise InstagramNotConfigured("IG_GRAPH_VERSION inválida (ex.: v21.0)")
        self.user_id = user_id
        self.version = version
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self._token = token
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        # trust_env=False: não manda o header para um proxy que esteja no ambiente.
        # follow_redirects=False: o token não segue para outro host.
        self._http = httpx.Client(
            base_url=f"{GRAPH_HOST}/{version}",
            headers={"Authorization": f"Bearer {token}", "User-Agent": "union-veiculos-painel"},
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"InstagramClient(user_id={self.user_id!r}, version={self.version!r})"

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "InstagramClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _redact(self, text: str) -> str:
        if self._token and self._token in text:
            text = text.replace(self._token, "[omitido]")
        return text

    def _reject_token_field(self, bag: dict | None) -> None:
        if bag and "access_token" in bag:
            raise GraphAPIError("pedido inválido")

    def _request(self, method: str, path: str, *, params: dict | None = None, data: dict | None = None) -> dict:
        self._reject_token_field(params)
        self._reject_token_field(data)
        try:
            response = self._http.request(method, path, params=params, data=data)
        except httpx.HTTPError:
            raise GraphAPIError("falha de rede com a Graph API")
        if 300 <= response.status_code < 400:
            raise GraphAPIError(f"Graph API redirecionou (HTTP {response.status_code})",
                                http_status=response.status_code)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code >= 400 or (isinstance(payload, dict) and "error" in payload):
            raise self._api_error(response.status_code, payload)
        if not isinstance(payload, dict):
            raise GraphAPIError("Graph API devolveu uma resposta que não é JSON",
                                http_status=response.status_code)
        return payload

    def _api_error(self, status: int, payload) -> GraphAPIError:
        err = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(err, dict):
            return GraphAPIError(f"Graph API respondeu HTTP {status}", http_status=status)
        message = self._redact(str(err.get("message") or "erro desconhecido"))
        code = err.get("code")
        text = f"Graph API: {message}"
        if code is not None:
            text += f" (código {code})"
        sub = err.get("error_subcode")
        if sub is not None:
            text += f" (subcódigo {sub})"
        trace = err.get("fbtrace_id")
        if trace:
            text += f" [fbtrace {self._redact(str(trace))}]"
        return GraphAPIError(text, http_status=status, code=code)

    def _get(self, path: str, params: dict | None = None) -> dict:
        return self._request("GET", path, params=params)

    def _post(self, path: str, data: dict) -> dict:
        return self._request("POST", path, data=data)

    def _require_id(self, payload: dict, what: str) -> str:
        media_id = payload.get("id")
        if not isinstance(media_id, str) or not _ID_RE.fullmatch(media_id):
            raise GraphAPIError(f"a Graph API não devolveu o id {what}")
        return media_id

    def username(self) -> str:
        data = self._get(f"/{self.user_id}", {"fields": "username"})
        name = data.get("username")
        if not isinstance(name, str) or not name.strip():
            raise GraphAPIError("resposta sem username")
        return name.strip()

    def publishing_limit(self) -> PublishingLimit:
        payload = self._get(f"/{self.user_id}/content_publishing_limit")
        row = payload
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            row = data[0]
        if not isinstance(row, dict) or "quota_usage" not in row:
            raise GraphAPIError("content_publishing_limit sem quota_usage")
        config = row.get("config") if isinstance(row.get("config"), dict) else {}
        try:
            used = int(row["quota_usage"])
            total = int(config.get("quota_total") or row.get("quota_total") or 50)
            duration = int(config.get("quota_duration") or row.get("quota_duration") or 86400)
        except (TypeError, ValueError) as exc:
            raise GraphAPIError("content_publishing_limit inválido") from exc
        return PublishingLimit(used=used, total=total, duration=duration)

    def create_image_container(self, image_url: str, *, caption: str | None = None,
                               is_carousel_item: bool = False) -> str:
        data = {"image_url": image_url}
        if caption:
            data["caption"] = caption
        if is_carousel_item:
            data["is_carousel_item"] = "true"
        return self._require_id(self._post(f"/{self.user_id}/media", data), "do container")

    def create_carousel_container(self, children: list[str], caption: str | None) -> str:
        if not CAROUSEL_MIN <= len(children) <= CAROUSEL_MAX:
            raise GraphAPIError("carrossel precisa de 2 a 10 imagens")
        data = {"media_type": "CAROUSEL", "children": ",".join(children)}
        if caption:
            data["caption"] = caption
        return self._require_id(self._post(f"/{self.user_id}/media", data), "do carrossel")

    def create_story_container(self, image_url: str) -> str:
        data = {"image_url": image_url, "media_type": "STORIES"}
        return self._require_id(self._post(f"/{self.user_id}/media", data), "do story")

    def container_status(self, container_id: str) -> dict:
        return self._get(f"/{container_id}", {"fields": "status_code,status"})

    def wait_until_finished(self, container_id: str, deadline: float) -> None:
        """Espera status_code FINISHED. ERROR e EXPIRED falham na hora. Estourar o prazo não publica."""
        while True:
            info = self.container_status(container_id)
            code = str(info.get("status_code") or "").upper()
            if code == "FINISHED":
                return
            if code in {"ERROR", "EXPIRED"}:
                detail = self._redact(str(info.get("status") or "")).strip()
                message = f"o Instagram recusou a mídia ({code})"
                if detail:
                    message += f": {detail}"
                raise GraphAPIError(message)
            if self._clock() >= deadline:
                last = code or "desconhecido"
                raise GraphTimeout(f"a mídia não ficou pronta a tempo (último status: {last}). Nada foi publicado.")
            self._sleep(self.poll_interval)

    def media_publish(self, creation_id: str) -> str:
        return self._require_id(
            self._post(f"/{self.user_id}/media_publish", {"creation_id": creation_id}),
            "da mídia",
        )

    def permalink(self, media_id: str) -> str | None:
        """None se a API não devolver um https. O post já existe nesse ponto: não levanta."""
        try:
            data = self._get(f"/{media_id}", {"fields": "permalink"})
        except GraphAPIError:
            return None
        link = data.get("permalink")
        if isinstance(link, str) and link.startswith("https://") and len(link) <= 500:
            return link
        return None

    def _deadline(self) -> float:
        return self._clock() + self.poll_timeout

    def publish_single(self, image_url: str, caption: str | None) -> PublishResult:
        deadline = self._deadline()
        container = self.create_image_container(image_url, caption=caption)
        self.wait_until_finished(container, deadline)
        media_id = self.media_publish(container)
        return PublishResult(media_id, self.permalink(media_id))

    def publish_carousel(self, image_urls: list[str], caption: str | None) -> PublishResult:
        urls = list(image_urls)
        if not CAROUSEL_MIN <= len(urls) <= CAROUSEL_MAX:
            raise GraphAPIError("carrossel precisa de 2 a 10 imagens")
        deadline = self._deadline()
        children = []
        for url in urls:
            container = self.create_image_container(url, is_carousel_item=True)
            self.wait_until_finished(container, deadline)
            children.append(container)
        parent = self.create_carousel_container(children, caption)
        self.wait_until_finished(parent, deadline)
        media_id = self.media_publish(parent)
        return PublishResult(media_id, self.permalink(media_id))

    def publish_story(self, image_url: str) -> PublishResult:
        deadline = self._deadline()
        container = self.create_story_container(image_url)
        self.wait_until_finished(container, deadline)
        media_id = self.media_publish(container)
        return PublishResult(media_id, self.permalink(media_id))
