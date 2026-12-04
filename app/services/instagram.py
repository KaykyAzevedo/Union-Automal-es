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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx

DEFAULT_VERSION = "v21.0"
GRAPH_HOST = "https://graph.facebook.com"
_VERSION_RE = re.compile(r"^v\d+\.\d+$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
POLL_INTERVAL = 1.0
POLL_TIMEOUT = 45.0  # imagem única e story
# Carrossel: filhos criados e consultados em paralelo. Prazos contam desde o 1º POST de cada etapa.
# 120 + 90 + publish/permalink cabem no maxDuration de 300 s da função (vercel.json).
CHILDREN_POLL_TIMEOUT = 120.0
CAROUSEL_POLL_TIMEOUT = 90.0
CAROUSEL_WORKERS = 10
CAROUSEL_MIN = 2
CAROUSEL_MAX = 10
# Filho do carrossel: a Meta às vezes não consegue baixar a imagem recém-renderizada (render frio)
# e devolve 9004 / 2207052 ("Only photo or video can be accepted as media type"). Rodar de novo
# costuma passar, então só esse filho é recriado, poucas vezes e dentro do prazo dos filhos.
CHILD_RETRIES = 2
CHILD_RETRY_DELAY = 3.0
_MEDIA_FETCH_CODE = 9004
_MEDIA_FETCH_SUBCODE = 2207052


class InstagramError(Exception):
    """Erro seguro para devolver ao chamador. A mensagem não traz o token."""


class InstagramNotConfigured(InstagramError):
    pass


class GraphAPIError(InstagramError):
    def __init__(self, message: str, *, http_status: int | None = None, code: int | str | None = None,
                 subcode: int | str | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.subcode = subcode

    @property
    def media_fetch_failed(self) -> bool:
        """A Meta não conseguiu baixar/ler a imagem (9004 / 2207052). Costuma ser passageiro."""
        return (str(self.code) == str(_MEDIA_FETCH_CODE)
                or str(self.subcode) == str(_MEDIA_FETCH_SUBCODE))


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
                 children_timeout: float = CHILDREN_POLL_TIMEOUT,
                 carousel_timeout: float = CAROUSEL_POLL_TIMEOUT,
                 workers: int = CAROUSEL_WORKERS, sleep=None, clock=None):
        if not token or not user_id or not user_id.isdigit():
            raise InstagramNotConfigured("IG_ACCESS_TOKEN ou IG_USER_ID não configurado")
        if not _VERSION_RE.fullmatch(version):
            raise InstagramNotConfigured("IG_GRAPH_VERSION inválida (ex.: v21.0)")
        self.user_id = user_id
        self.version = version
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self.children_timeout = children_timeout
        self.carousel_timeout = carousel_timeout
        self.workers = max(1, int(workers))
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
        return GraphAPIError(text, http_status=status, code=code, subcode=sub)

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

    def _check_status(self, info: dict) -> bool:
        """True se FINISHED. ERROR e EXPIRED levantam GraphAPIError."""
        code = str(info.get("status_code") or "").upper()
        if code == "FINISHED":
            return True
        if code in {"ERROR", "EXPIRED"}:
            detail = self._redact(str(info.get("status") or "")).strip()
            message = f"o Instagram recusou a mídia ({code})"
            if detail:
                message += f": {detail}"
            raise GraphAPIError(message)
        return False

    def wait_until_finished(self, container_id: str, deadline: float) -> None:
        """Espera status_code FINISHED. ERROR e EXPIRED falham na hora. Estourar o prazo não publica."""
        while True:
            info = self.container_status(container_id)
            if self._check_status(info):
                return
            if self._clock() >= deadline:
                last = str(info.get("status_code") or "").upper() or "desconhecido"
                raise GraphTimeout(f"a mídia não ficou pronta a tempo (último status: {last}). Nada foi publicado.")
            self._sleep(self.poll_interval)

    def wait_all_finished(self, container_ids: list[str], deadline: float, pool: ThreadPoolExecutor) -> None:
        """Como wait_until_finished, para vários: cada rodada consulta em paralelo os que faltam.
        Qualquer ERROR/EXPIRED falha na hora (sem esperar os outros)."""
        pending = list(dict.fromkeys(container_ids))
        while pending:
            infos = list(pool.map(self.container_status, pending))
            still = []
            for container_id, info in zip(pending, infos):
                if not self._check_status(info):
                    still.append((container_id, str(info.get("status_code") or "").upper()))
            pending = [container_id for container_id, _code in still]
            if not pending:
                return
            if self._clock() >= deadline:
                last = ", ".join(sorted({code or "desconhecido" for _cid, code in still}))
                raise GraphTimeout(
                    f"{len(pending)} imagem(ns) do carrossel não ficaram prontas a tempo "
                    f"(último status: {last}). Nada foi publicado.")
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

    def recent_media(self, limit: int = 200, page_size: int = 50) -> list[dict]:
        """Só leitura: GET /{ig-user}/media com id, caption, permalink e timestamp, do mais novo
        para o mais antigo, paginando pelo cursor `after` até `limit` itens. Não segue a URL
        `paging.next` (ela traria o token na query)."""
        items: list[dict] = []
        after = None
        while len(items) < limit:
            params = {"fields": "id,caption,permalink,timestamp", "limit": str(min(page_size, limit - len(items)))}
            if after:
                params["after"] = after
            payload = self._get(f"/{self.user_id}/media", params)
            data = payload.get("data")
            if not isinstance(data, list) or not data:
                break
            items.extend(item for item in data if isinstance(item, dict) and isinstance(item.get("id"), str))
            paging = payload.get("paging") if isinstance(payload.get("paging"), dict) else {}
            cursors = paging.get("cursors") if isinstance(paging.get("cursors"), dict) else {}
            after = cursors.get("after") if paging.get("next") else None
            if not isinstance(after, str) or not after:
                break
        return items[:limit]

    def _deadline(self) -> float:
        return self._clock() + self.poll_timeout

    def _published(self, creation_id: str) -> PublishResult:
        media_id = self.media_publish(creation_id)
        return PublishResult(media_id, self.permalink(media_id))

    def prepare_single(self, image_url: str, caption: str | None) -> str:
        """Cria o container da imagem única e espera FINISHED. Não publica. Devolve o creation_id."""
        deadline = self._deadline()
        container = self.create_image_container(image_url, caption=caption)
        self.wait_until_finished(container, deadline)
        return container

    def prepare_story(self, image_url: str) -> str:
        """Cria o container do story e espera FINISHED. Não publica. Devolve o creation_id."""
        deadline = self._deadline()
        container = self.create_story_container(image_url)
        self.wait_until_finished(container, deadline)
        return container

    def _create_child(self, image_url: str, deadline: float, retries: list[int], index: int) -> str:
        """Cria um filho do carrossel. Só a falha da Meta ao baixar a imagem (9004 / 2207052) é
        repetida, até CHILD_RETRIES vezes e sem passar do prazo dos filhos; o resto falha na hora.
        `retries[index]` conta as retentativas deste filho (cada thread mexe só no seu índice)."""
        attempt = 0
        while True:
            try:
                return self.create_image_container(image_url, is_carousel_item=True)
            except GraphAPIError as exc:
                if (not exc.media_fetch_failed or attempt >= CHILD_RETRIES
                        or self._clock() + CHILD_RETRY_DELAY >= deadline):
                    raise
            attempt += 1
            retries[index] = attempt
            self._sleep(CHILD_RETRY_DELAY)

    def prepare_carousel(self, image_urls: list[str], caption: str | None) -> tuple[str, dict]:
        """Tudo do carrossel menos o media_publish: cria os filhos em paralelo, espera todos
        FINISHED (consultas em paralelo, ERROR falha na hora), cria o container CAROUSEL e espera
        FINISHED. Devolve (creation_id, tempos em segundos). Nada aparece no perfil; o container
        expira sozinho em 24h se ninguém publicar. Serve para validar na Graph API real."""
        urls = list(image_urls)
        if not CAROUSEL_MIN <= len(urls) <= CAROUSEL_MAX:
            raise GraphAPIError("carrossel precisa de 2 a 10 imagens")
        timings: dict[str, float | int] = {}
        start = self._clock()

        def mark(name: str, since: float) -> float:
            now = self._clock()
            timings[name] = round(now - since, 3)
            return now

        with ThreadPoolExecutor(max_workers=min(self.workers, len(urls)),
                                thread_name_prefix="ig-carrossel") as pool:
            deadline = start + self.children_timeout
            retries = [0] * len(urls)
            futures = [pool.submit(self._create_child, url, deadline, retries, index)
                       for index, url in enumerate(urls)]
            children = [future.result() for future in futures]  # ordem das URLs = ordem dos slides
            step = mark("criar_filhos", start)
            timings["retentativas"] = sum(retries)
            self.wait_all_finished(children, deadline, pool)
            step = mark("filhos_prontos", step)
        parent_start = step
        parent = self.create_carousel_container(children, caption)
        step = mark("criar_carrossel", step)
        self.wait_until_finished(parent, parent_start + self.carousel_timeout)
        mark("carrossel_pronto", step)
        timings["total"] = round(self._clock() - start, 3)
        timings["filhos"] = len(children)
        return parent, timings

    def publish_single(self, image_url: str, caption: str | None) -> PublishResult:
        return self._published(self.prepare_single(image_url, caption))

    def publish_carousel(self, image_urls: list[str], caption: str | None) -> PublishResult:
        creation_id, _timings = self.prepare_carousel(image_urls, caption)
        return self._published(creation_id)

    def publish_story(self, image_url: str) -> PublishResult:
        return self._published(self.prepare_story(image_url))
