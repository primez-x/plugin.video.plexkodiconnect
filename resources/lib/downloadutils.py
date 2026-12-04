#!/usr/bin/env python
# -*- coding: utf-8 -*-
from logging import getLogger
import threading

from . import utils, clientinfo, app

# requests (with urllib3, charset_normalizer, http.cookiejar, ...) is most of
# the import time of a widget process. Import it on the first request only:
# listings served from PKC's caches (Discover hubs, the Watchlist) never send
# one.
_REQUESTS = None


def _requests():
    global _REQUESTS
    if _REQUESTS is None:
        import requests
        import requests.adapters
        import requests.exceptions
        import requests.packages.urllib3

        # Disable annoying requests warnings
        requests.packages.urllib3.disable_warnings()
        _REQUESTS = requests
    return _REQUESTS


def __getattr__(name):
    """Keep downloadutils.requests and downloadutils.exceptions available."""
    if name == "requests":
        return _requests()
    if name == "exceptions":
        return _requests().exceptions
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


# A lazily-created Session per thread for ``authenticate=False`` calls
# (plex.tv, discover.provider.plex.tv, metadata.provider.plex.tv).  These
# hosts are hit repeatedly during Discover browsing and Watchlist status
# resolution. Reusing a Session avoids a full TLS handshake (~80 ms) on every
# call. A requests.Session is not thread-safe, and Starlight downloads with
# several threads at once: every thread gets a separate Session.
_DISCOVER_SESSIONS = threading.local()


def _discover_session():
    session = getattr(_DISCOVER_SESSIONS, "session", None)
    if session is None:
        requests = _requests()
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=4, pool_maxsize=8, max_retries=1
        )
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _DISCOVER_SESSIONS.session = session
    return session


###############################################################################

LOG = getLogger("PLEX.download")

###############################################################################

# Pooled connections to the PMS beyond the sync download threads, e.g. for
# playback, Companion and widget requests running at the same time
EXTRA_POOL_CONNECTIONS = 6
MIN_POOL_MAXSIZE = 16


def _pool_maxsize():
    try:
        threads = int(utils.settings("syncThreadNumber") or 10)
    except ValueError:
        threads = 10
    return max(MIN_POOL_MAXSIZE, threads + EXTRA_POOL_CONNECTIONS)


def _looks_like_json(response):
    """
    True if the PMS answered with JSON, judged by the Content-Type or the
    first non-whitespace byte. Avoids a failing XML parse for every JSON
    answer
    """
    content_type = response.headers.get("Content-Type", "").lower()
    if "json" in content_type:
        return True
    if "xml" in content_type:
        return False
    return response.content.lstrip()[:1] in (b"{", b"[")


def _parse_xml(content):
    """Returns the etree root of the XML content or None"""
    try:
        return utils.etree.fromstring(content)
    except Exception:
        return None


class DownloadUtils(object):
    """
    Manages any up/downloads with PKC. Careful to initiate correctly
    Use startSession() to initiate.
    If not initiated, e.g. SSL check will fallback to False
    """

    # Borg - multiple instances, shared state
    _shared_state = {}

    # How many consecutive connection failures (unreachable/timeout only,
    # not SSL or HTTP errors) before declaring PMS dead? One slow response
    # during a multi-threaded sync must not flip the whole add-on offline.
    connection_attempts = 3
    count_error = 0
    _count_lock = threading.Lock()
    # How many 401 returns before declaring unauthorized?
    unauthorized_attempts = 2
    count_unauthorized = 0
    # How long should we wait for an answer from the
    timeout = 30.0

    def __init__(self):
        self.__dict__ = self._shared_state

    def setSSL(self):
        """
        certificate must be path to certificate or 'None'
        """
        verifySSL = app.CONN.verify_ssl_cert
        certificate = app.CONN.ssl_cert_path
        # Set the session's parameters
        self.s.verify = verifySSL
        if certificate:
            self.s.cert = certificate
        LOG.debug("Verify SSL certificates set to: %s", verifySSL)
        LOG.debug("SSL client side certificate set to: %s", certificate)

    def startSession(self, reset=False):
        """
        User should be authenticated when this method is called
        """
        if not reset and hasattr(self, "s"):
            LOG.debug("Requests session already alive, reusing")
            return
        # Start session
        requests = _requests()
        self.s = requests.Session()

        self.deviceId = clientinfo.getDeviceId()
        # Attach authenticated header to the session. Keep the requests
        # defaults such as "Accept-Encoding: gzip, deflate" and keep-alive
        self.s.headers.update(clientinfo.getXArgsDeviceInfo())
        self.s.encoding = "utf-8"
        # Set SSL settings
        self.setSSL()

        # Counters to declare PMS dead or unauthorized
        if reset is True:
            self.count_error = 0
            self.count_unauthorized = 0

        # Retry connections to the server. Keep a pooled connection for each
        # sync download thread plus the service's other concurrent requests
        pool_maxsize = _pool_maxsize()
        self.s.mount("http://", requests.adapters.HTTPAdapter(
            max_retries=1, pool_maxsize=pool_maxsize))
        self.s.mount("https://", requests.adapters.HTTPAdapter(
            max_retries=1, pool_maxsize=pool_maxsize))

        LOG.debug("Requests session started on: %s", app.CONN.server)

    def stopSession(self):
        try:
            self.s.close()
        except Exception:
            LOG.info("Requests session already closed")
        try:
            del self.s
        except AttributeError:
            pass
        LOG.info("Request session stopped")

    @staticmethod
    def getHeader(options=None):
        header = clientinfo.getXArgsDeviceInfo()
        if options is not None:
            header.update(options)
        return header

    @staticmethod
    def _doDownload(s, action_type, **kwargs):
        if action_type == "GET":
            r = s.get(**kwargs)
        elif action_type == "POST":
            r = s.post(**kwargs)
        elif action_type == "DELETE":
            r = s.delete(**kwargs)
        elif action_type == "OPTIONS":
            r = s.options(**kwargs)
        elif action_type == "PUT":
            r = s.put(**kwargs)
        return r

    def downloadUrl(
        self,
        url,
        action_type="GET",
        postBody=None,
        parameters=None,
        authenticate=True,
        headerOptions=None,
        verifySSL=True,
        timeout=None,
        return_response=False,
        headerOverride=None,
        reraise=False,
        allow_redirects=True,
    ):
        """
        Override SSL check with verifySSL=False

        If authenticate=True, existing request session will be used/started
        Otherwise, 'empty' request will be made

        Returns:
            None              If an error occured
            True               If connection worked but no body was received
            401, ...           integer if PMS answered with HTTP error 401
                               (unauthorized) or other http error codes
            xml                xml etree root object, if applicable
            json               json() object, if applicable
            <response-object>  if return_response=True is set
        """
        exceptions = _requests().exceptions
        kwargs = {"timeout": self.timeout}
        kwargs["allow_redirects"] = allow_redirects
        if authenticate is True:
            # Get requests session
            try:
                s = self.s
            except AttributeError:
                LOG.info("Request session does not exist: start one")
                self.startSession()
                s = self.s
            # Replace for the real values
            url = url.replace("{server}", app.CONN.server)
        else:
            # User is not (yet) authenticated. Used to communicate with
            # plex.tv and to check for PMS servers.  Use a shared Session so
            # repeated calls to discover/metadata hosts reuse their TLS
            # connection instead of paying a full handshake each time.
            s = _discover_session()
            if not headerOverride:
                headerOptions = self.getHeader(options=headerOptions)
            else:
                headerOptions = headerOverride
            kwargs["verify"] = app.CONN.verify_ssl_cert
            if app.CONN.ssl_cert_path:
                kwargs["cert"] = app.CONN.ssl_cert_path

        # Set the variables we were passed (fallback to request session
        # otherwise - faster)
        kwargs["url"] = url
        if verifySSL is False:
            kwargs["verify"] = False
        if headerOptions is not None:
            kwargs["headers"] = headerOptions
        if postBody is not None:
            kwargs["data"] = postBody
        if parameters is not None:
            kwargs["params"] = parameters
        if timeout is not None:
            kwargs["timeout"] = timeout

        # ACTUAL DOWNLOAD HAPPENING HERE
        success = False
        connection_failed = False
        try:
            r = self._doDownload(s, action_type, **kwargs)

        # THE EXCEPTIONS
        except exceptions.SSLError as e:
            LOG.warn("Invalid SSL certificate for: %s", url)
            LOG.warn(e)
            if reraise:
                raise
        except exceptions.ConnectionError as e:
            # Connection error
            connection_failed = True
            LOG.warn("Server unreachable at: %s", url)
            LOG.warn(e)
            if reraise:
                raise
        except exceptions.Timeout as e:
            connection_failed = True
            LOG.warn("Server timeout at: %s", url)
            LOG.warn(e)
            if reraise:
                raise
        except exceptions.HTTPError as e:
            LOG.warn("HTTP Error at %s", url)
            LOG.warn(e)
            if reraise:
                raise
        except exceptions.TooManyRedirects as e:
            LOG.warn("Too many redirects connecting to: %s", url)
            LOG.warn(e)
            if reraise:
                raise
        except exceptions.RequestException as e:
            LOG.warn("Unknown error connecting to: %s", url)
            LOG.warn(e)
            if reraise:
                raise
        except SystemExit:
            LOG.info("SystemExit detected, aborting download")
            self.stopSession()
            if reraise:
                raise
        except Exception:
            LOG.warn("Unknown error while downloading. Traceback:")
            import traceback

            LOG.warn(traceback.format_exc())
            if reraise:
                raise

        # THE RESPONSE #####
        else:
            success = True
            # We COULD contact the PMS, hence it ain't dead
            if authenticate is True:
                with self._count_lock:
                    self.count_error = 0
                    if r.status_code != 401:
                        self.count_unauthorized = 0

            if return_response is True:
                # return the entire response object
                return r

            elif r.status_code == 204:
                # No body in the response
                # But read (empty) content to release connection back to pool
                # (see requests: keep-alive documentation)
                r.content
                return True

            elif r.status_code == 401:
                if authenticate is False:
                    # Called when checking a connect - no need for rash action
                    return 401
                r.encoding = "utf-8"
                LOG.warn("HTTP error 401 from PMS %s", url)
                LOG.info(r.text)
                if "401 Unauthorized" in r.text:
                    # Truly unauthorized
                    self.count_unauthorized += 1
                    if self.count_unauthorized >= self.unauthorized_attempts:
                        LOG.warn("We seem to be truly unauthorized for PMS" " %s ", url)
                        # Unauthorized access, user no longer has access
                        app.ACCOUNT.log_out()
                        utils.dialog(
                            "notification",
                            utils.lang(29999),
                            utils.lang(30017),
                            icon="{error}",
                        )
                else:
                    # there might be other 401 where e.g. PMS under strain
                    LOG.info("PMS might only be under strain")
                return 401

            elif r.status_code in (200, 201):
                # 200: OK
                # 201: Created
                # Parse the likely format first, the other one as fallback
                is_json = _looks_like_json(r)
                if not is_json:
                    xml = _parse_xml(r.content)
                    if xml is not None:
                        return xml
                r.encoding = "utf-8"
                if r.text == "":
                    # Answer does not contain a body
                    return True
                try:
                    # UNICODE - JSON object
                    return r.json()
                except Exception:
                    xml = _parse_xml(r.content) if is_json else None
                    if xml is not None:
                        return xml
                    if "200 OK" in r.text:
                        # Received fucked up OK from PMS on playstate
                        # update
                        pass
                    else:
                        LOG.warn("Unable to convert the response for: " "%s", url)
                        LOG.warn("Received headers were: %s", r.headers)
                        LOG.warn("Received text: %s", r.text)
                    return True
            elif r.status_code == 403:
                # E.g. deleting a PMS item
                LOG.warn("PMS sent 403: Forbidden error for url %s", url)
                return
            else:
                r.encoding = "utf-8"
                LOG.warn(
                    "Unknown answer from PMS %s with status code %s: %s",
                    url,
                    r.status_code,
                    r.text,
                )
                return True

        finally:
            if not success and authenticate and connection_failed:
                # Only unreachable/timeout failures say anything about the
                # PMS being dead; SSL/HTTP/parse errors do not
                with self._count_lock:
                    self.count_error += 1
                    declare_dead = self.count_error >= self.connection_attempts
                if declare_dead:
                    LOG.warn(
                        "Failed to connect to %s too many times. " "Declare PMS dead",
                        url,
                    )
                    app.CONN.online = False
