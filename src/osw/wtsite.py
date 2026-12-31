"""Generic extension of mwclient.site, mainly to provide multi-slot page handling and
caching OpenSemanticLab specific features are located in osw.core.OSW
"""

import functools
import json
import logging
import os
import re
import shutil
import threading
import urllib.parse
import xml.etree.ElementTree as et
from copy import deepcopy
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from pprint import pformat
from time import sleep
from typing import IO, Any, Callable, Dict, List, Optional, Tuple, Union

import mwclient
import pyld
import requests
from jsonpath_ng.ext import parse
from mwclient.page import Page as MwPage
from opensemantic.v1 import OswBaseModel
from pydantic.v1 import FilePath
from typing_extensions import deprecated

import osw.model.page_package as package
import osw.utils.util as ut
import osw.wiki_tools as wt
from osw.auth import CredentialManager
from osw.utils.regex_pattern import REGEX_PATTERN_LIB
from osw.utils.util import parallelize
from osw.utils.wiki import get_osw_id

_logger = logging.getLogger(__name__)

# Constants
SLOTS = {
    "main": {"content_model": "wikitext", "content_template": ""},
    "header": {"content_model": "wikitext", "content_template": ""},
    "footer": {"content_model": "wikitext", "content_template": ""},
    "jsondata": {"content_model": "json", "content_template": ""},
    "jsonschema": {"content_model": "json", "content_template": ""},
    "template": {"content_model": "wikitext", "content_template": ""},
    "header_template": {"content_model": "wikitext", "content_template": ""},
    "footer_template": {"content_model": "wikitext", "content_template": ""},
    "data_template": {"content_model": "wikitext", "content_template": ""},
    "schema_template": {"content_model": "wikitext", "content_template": ""},
}


def slot_file_name(
    dump_name: str,
    slot_key: str,
    content_model: str,
    skip_slot_suffix_for_main: bool = False,
) -> str:
    """The file name WtPage.dump gives the content of one slot.

    ``<name>.slot_<slot>.<content_model>`` (Scribunto is written as ``lua``);
    with ``skip_slot_suffix_for_main`` the main slot is ``<name>.<content_model>``.
    The name may contain "/" for subpages: split it to get the path parts.
    """
    if content_model == "Scribunto":
        content_model = "lua"
    if slot_key == "main" and skip_slot_suffix_for_main:
        return f"{dump_name}.{content_model}"
    return f"{dump_name}.slot_{slot_key}.{content_model}"


def slot_file_text(content) -> str:
    """The text WtPage.dump writes for the content of one slot."""
    if isinstance(content, (dict, list)):
        return json.dumps(content, indent=4, ensure_ascii=False)
    return content


def split_page_title(
    title: str, unknown_namespace_in_main: bool = False
) -> Tuple[str, str, str]:
    """Split a full page title into name, namespace and namespace constant.

    Parameters
    ----------
    title
        The full page title, e.g. "Item:OSW123" or "Category:Foo".
    unknown_namespace_in_main
        False (WtPage.dump): the name is the part after the last ":" and an unknown
        prefix becomes the constant "NS_" + prefix in upper case.
        True (page transfer): a prefix that is not a known namespace stays part of
        the name in NS_MAIN, so every title survives a round trip unchanged. The
        name is the part after the first ":".

    Returns
    -------
        (name, namespace, namespace constant), e.g.
        ("OSW123", "Item", "NS_ITEM"). The namespace of a title without prefix
        is "Main".
    """
    if unknown_namespace_in_main:
        if ":" in title:
            prefix, name = title.split(":", 1)
            const = package.NAMESPACE_TO_NAMESPACE_CONST_MAPPING.get(prefix)
            if const is not None:
                return name, prefix, const
        return title, "Main", "NS_MAIN"
    name = title.split(":")[-1]
    namespace = title.split(":")[0] if ":" in title else "Main"
    const = "NS_" + namespace.upper()
    if namespace in package.NAMESPACE_TO_NAMESPACE_CONST_MAPPING:
        const = package.NAMESPACE_TO_NAMESPACE_CONST_MAPPING[namespace]
    return name, namespace, const


def jsondata_label(jsondata: Any, str_only: bool = False) -> Optional[str]:
    """The label of a page for the page package: the "name" of its jsondata slot.

    Returns None if the jsondata is no dict or has no "name". With ``str_only``
    a name that is not a string is ignored as well.
    """
    if not isinstance(jsondata, dict) or "name" not in jsondata:
        return None
    label = jsondata["name"]
    if str_only and not isinstance(label, str):
        return None
    return label


def new_package_page(
    name: str,
    namespace_const: str,
    slot_models: Dict[str, str],
    folder: Optional[str] = None,
    file_stem: Optional[str] = None,
    skip_slot_suffix_for_main: bool = False,
    label: Optional[str] = None,
    has_file: bool = False,
) -> Tuple[package.PagePackagePage, Dict[str, str], Optional[str]]:
    """A PagePackagePage that points to the files WtPage.dump writes for a page.

    Parameters
    ----------
    name
        The page name without namespace (may contain "/" for subpages).
    namespace_const
        The namespace constant, e.g. "NS_ITEM".
    slot_models
        Content model of each slot to write, in the order of the slots.
    folder
        Namespace folder in the file paths, None for no folder.
    file_stem
        Base of the slot file names, by default the page name.
    skip_slot_suffix_for_main
        See slot_file_name.
    label
        The label of the page.
    has_file
        True for a file page whose binary is written to ``<folder>/<name>``.

    Returns
    -------
        (page, slot_paths, file_path). ``page`` has urlPath (main slot, url
        encoded), slots[x].urlPath (url encoded) and fileURLPath (not encoded).
        ``slot_paths`` maps each slot to its relative path with "/" as separator,
        ``file_path`` is the relative path of the binary or None.
    """
    package_page = package.PagePackagePage(
        name=name, namespace=namespace_const, slots={}
    )
    if label is not None:
        package_page.label = label
    prefix = folder + "/" if folder else ""
    slot_paths: Dict[str, str] = {}
    for slot_key, content_model in slot_models.items():
        file_name = slot_file_name(
            file_stem if file_stem is not None else name,
            slot_key,
            content_model,
            skip_slot_suffix_for_main,
        )
        slot_paths[slot_key] = prefix + file_name
        url_path = urllib.parse.quote(prefix + file_name)
        if slot_key == "main":
            package_page.urlPath = url_path
        else:
            package_page.slots[slot_key] = package.PagePackagePageSlot(urlPath=url_path)
    file_path = None
    if has_file:
        file_path = prefix + name
        package_page.fileURLPath = file_path
    return package_page, slot_paths, file_path


class SlotsIgnoredError(RuntimeError):
    """The wiki saved an edit but ignored some of its slots.

    MediaWiki ignores an ``editslots`` parameter ``slot_<role>`` for a role it
    does not have and only warns about it. The other slots of the edit are
    saved.
    """

    def __init__(self, title: str, ignored: List[str], written: List[str]):
        self.title = title
        self.ignored = ignored
        """The slots the wiki ignored."""
        self.written = written
        """The slots the wiki saved."""
        super().__init__(
            f"The wiki saved '{title}' without the slot(s) {', '.join(ignored)}: "
            "it has no such slot role."
        )


_UNRECOGNIZED_PARAMS = re.compile(r"Unrecognized parameters?: ([^.]+)\.")


def _ignored_slots(response) -> List[str]:
    """The slots named in 'Unrecognized parameter' warnings of an API response."""
    texts = []

    def collect(value):
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    if isinstance(response, dict):
        collect(response.get("warnings"))
    ignored = []
    for text in texts:
        for match in _UNRECOGNIZED_PARAMS.finditer(text):
            for name in match.group(1).split(","):
                name = name.strip()
                if name.startswith("slot_"):
                    ignored.append(name[len("slot_") :])
    return ignored


def _combine_into(update: dict, combined: dict) -> None:
    """Merges update into combined in place, recursing into nested dicts

    A nested dict is merged key by key, so keys only present in combined
    survive. Any other value replaces what is already there.

    Parameters
    ----------
    update
        The dict to take the new keys and values from.
    combined
        The dict to merge into. Modified in place.
    """
    for key, value in update.items():
        target = combined.get(key)
        if isinstance(value, dict):
            if not isinstance(target, dict):
                # nothing to merge with, so start from an empty dict rather
                # than storing a reference to the one in update
                target = combined[key] = {}
            _combine_into(value, target)
        else:
            combined[key] = value


# Classes
class WtSite:
    """A wrapper class of mwclient.Site, mainly to provide multi-slot page handling and
    caching"""

    class WtSiteConfig(OswBaseModel):
        """The configuration for a WtSite instance"""

        iri: str
        """The IRI of the wiki site, typically the domain"""
        cred_mngr: CredentialManager
        """The CredentialManager to use for authentication"""
        login: Optional[str]
        """The preferred login name when multiple logins are possible (not supported
        yet)"""
        connection_options: Optional[Dict[str, Any]] = None
        """Parameters for the mwclient.Site connection: Additional arguments to be
        passed to the requests.Session.request() method when performing API calls."""

    @deprecated("Use WtSiteConfig instead")
    class WtSiteLegacyConfig(OswBaseModel):
        """The legacy configuration for a WtSite instance"""

        site: mwclient.Site
        """the mwclient.Site to use for communication with the wiki"""

        class Config:
            arbitrary_types_allowed = True

    ALLOWED_FILE_EXTENSIONS_TTL = timedelta(hours=24)
    """how long a fetched list of accepted file extensions stays valid"""

    def __init__(self, config: Union[WtSiteConfig, WtSiteLegacyConfig]):
        """creates a new WtSite instance from a WtSiteConfig

        Parameters
        ----------
        config
            the WtSiteConfig or WtSiteLegacyConfig to create the WtSite from

        """

        # Serializes destructive mutations of the shared mwclient session
        # (cookie jar / tokens). Parallel uploads share one requests.Session, so
        # concurrent clears/re-logins would otherwise corrupt each other's state.
        # RLock (not Lock) because the edit() retry path may call _relogin() while
        # already holding this lock.
        self._session_lock = threading.RLock()

        scheme = "https"

        # Store credentials for potential re-login on session timeout
        self._cred_mngr = None
        self._iri = None

        if isinstance(config, WtSite.WtSiteLegacyConfig):
            self._site: mwclient.Site = config.site
            self._cred_mngr = None
            self._iri = None
        else:
            self._cred_mngr = config.cred_mngr
            self._iri = config.iri
            cred = config.cred_mngr.get_credential(
                CredentialManager.CredentialConfig(
                    iri=config.iri, fallback=CredentialManager.CredentialFallback.ask
                )
            )
            if "//" in config.iri:
                scheme = config.iri.split("://")[0]
                config.iri = config.iri.split("://")[1]
                self._iri = config.iri
            site_args = [config.iri]
            # increase pool_maxsize to improve performance with many requests to the same server
            # see: https://stackoverflow.com/questions/18466079/change-the-connection-pool-size-for-pythons-requests-module-when-in-threading
            session = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_maxsize=50)
            session.mount(scheme + "://", adapter)
            # verify=False is necessary for self-signed / outdated certificates
            site_kwargs = {
                "path": "/w/",
                "scheme": scheme,
                "pool": session,
                "do_init": False,  # do not initialize the site metadata for performance reasons
                "connection_options": {
                    "verify": True,
                },
            }
            if getattr(config, "connection_options", None) is not None:
                # merge connection_options into reqs
                site_kwargs["connection_options"] = {
                    **site_kwargs["connection_options"],
                    **config.connection_options,
                }
                # reqs might be a deprecated alias for "connection_options"
            if isinstance(cred, CredentialManager.UserPwdCredential):
                self._site = mwclient.Site(*site_args, **site_kwargs)
                self._site.login(username=cred.username, password=cred.password)
            elif isinstance(cred, CredentialManager.OAuth1Credential):
                site_kwargs.update(**{
                    "consumer_token": cred.consumer_token,
                    "consumer_secret": cred.consumer_secret,
                    "access_token": cred.access_token,
                    "access_secret": cred.access_secret,
                })
                self._site = mwclient.Site(*site_args, **site_kwargs)
            else:
                raise ValueError("Unsupported credential type: " + str(type(cred)))
            del cred

        # The page cache is used to store pages that already have been loaded from
        #  the wiki
        self._page_cache = {}
        self._cache_enabled = False

        # The file extensions the wiki accepts, read on demand and reused for
        #  ALLOWED_FILE_EXTENSIONS_TTL
        self._allowed_file_extensions = None

        # These two caches are always used, unlike the optional page cache above,
        #  because schema pages change rarely and resolving a category's @context
        #  chain costs one page read per level
        self._jsonld_context_cache = {}
        self._jsonld_page_context_cache = {}

    def _get_session_lock(self) -> threading.RLock:
        """Return the session lock, lazily creating it if absent.

        In normal use the lock is created in ``__init__`` before any worker
        threads exist. This fallback keeps WtSite instances that bypassed
        ``__init__`` (e.g. tests using ``WtSite.__new__``) working; those are
        single-threaded at construction, so the lazy creation is race-free.
        """
        lock = getattr(self, "_session_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._session_lock = lock
        return lock

    def __getstate__(self):
        """Drop the session lock when copying or pickling.

        A WtSite is deep-copied as a side effect of copying a WtPage, which
        happens on every store_entity() call (OSW._apply_overwrite_policy).
        threading.RLock cannot be copied, so exclude it here; the copy gets a
        fresh lock from _get_session_lock() on first use.
        """
        state = self.__dict__.copy()
        state.pop("_session_lock", None)
        return state

    def _relogin(self):
        """Re-login to the wiki site using stored credentials.

        This is used when the session has expired and a CSRF token refresh
        alone is not sufficient to restore the connection.
        """
        if self._cred_mngr is None or self._iri is None:
            raise RuntimeError(
                "Cannot re-login: no credentials stored. "
                "This WtSite was created from a legacy config."
            )
        cred = self._cred_mngr.get_credential(
            CredentialManager.CredentialConfig(
                iri=self._iri,
                fallback=CredentialManager.CredentialFallback.none,
            )
        )
        if isinstance(cred, CredentialManager.UserPwdCredential):
            # Stale session cookies cause MediaWiki to abort the login flow with
            # "Unable to continue login. Your session most likely timed out."
            # Clear client-side session state so login starts from a clean slate.
            # Hold the session lock so in-flight parallel uploads cannot read the
            # cookie jar / tokens while they are being wiped and rebuilt.
            with self._get_session_lock():
                self._site.connection.cookies.clear()
                self._site.tokens.clear()
                self._site.login(username=cred.username, password=cred.password)
        else:
            raise RuntimeError(
                "Re-login is only supported for username/password credentials."
            )
        del cred

    @property
    def mw_site(self) -> mwclient.client.Site:
        """Returns the mwclient.Site object of the WtSite instance"""
        return self._site

    @classmethod
    @deprecated("Use contructor instead")
    def from_domain(
        cls,
        domain: str = None,
        password_file: Union[str, FilePath] = None,
        credentials: dict = None,
    ):
        """creates a new WtSite instance from a domain and a password file

        Parameters
        ----------
        domain
            the wiki domain, by default None
        password_file
            password file with credentials for the wiki site, by default None
        credentials
            credentials of the wiki site, by default None

        Returns
        -------
            a new WtSite instance
        """
        if credentials is None:
            site = wt.create_site_object(domain, password_file)
        else:
            site = wt.create_site_object(domain, "", credentials)
        return cls(WtSite.WtSiteLegacyConfig(site=site))

    @classmethod
    @deprecated("Use contructor instead")
    def from_credentials(
        cls,
        credentials: Union[Dict[str, Dict[str, str]], str, FilePath],
        key: Union[str, int] = 0,
    ):
        """

        Parameters
        ----------
        credentials:
            A dictionary of credentials or a path to a credentials file, expected to
            contain keys 'username' and 'password'.
        key:
            The key of the credentials-dictionary (domain) or the index of the key.
            By default, the first key is used.

        Returns
        -------

        """

        if isinstance(credentials, str) or isinstance(credentials, Path):
            _domains, accounts = wt.read_domains_from_credentials_file(credentials)
        else:
            accounts = credentials
        if isinstance(key, int):
            _domain = list(accounts.keys())[key]
        else:
            _domain = key
        _domain = _domain
        _credentials: Dict = accounts[_domain]
        # todo: research why nested typing doesn't work as expected fo the dictionary
        site = wt.create_site_object(_domain, "", _credentials)
        return cls(WtSite.WtSiteLegacyConfig(site=site))

    def try_and_renew_token(func):
        """Tries to execute the method call. If the auth token has expired already,
        the token is renewed and the method call is retried. If that also fails
        (e.g. because the session itself has expired), a full re-login is attempted.

        This decorator should be used closest to the function definition (before
        any other decorator).
        """

        def wrapper(self, *args, **kwargs):
            try:
                return func(self, *args, **kwargs)
            except mwclient.errors.APIError:
                try:
                    # First try: refresh the CSRF token
                    self._site.get_token("csrf", force=True)
                    return func(self, *args, **kwargs)
                except mwclient.errors.APIError:
                    # Second try: full re-login (session may have expired)
                    self._relogin()
                    return func(self, *args, **kwargs)

        return wrapper

    @try_and_renew_token
    def download_file(self, full_title: str) -> IO:
        """Open a download stream of the file of the page ``full_title``.

        Downloads through ``api.php?action=download`` over the session of this
        site. A wiki that denies anonymous reads answers the direct file URL
        with an HTML error page for a login that is valid for the API only, e.g.
        a bot password. The direct URL is the fallback when the FileApi
        extension is not installed or the API request fails. When the API
        denies the read (``readapidenied``), an ``APIError`` is raised, so the
        decorator renews the token and, if that does not help, logs in again
        before the download is retried.

        Parameters
        ----------
        full_title
            The full title of the file page, e.g. "File:OSW123.png"

        Returns
        -------
            The raw response stream. The caller reads and closes it.
        """
        mw_site = self._site
        web_api_failed = False
        file_not_found = False
        response = None
        try:
            url = (
                f"{mw_site.scheme}://"
                f"{mw_site.host}"
                f"{mw_site.path}"
                "api.php?action=download&format=json&title="
                + urllib.parse.quote(full_title, safe=":/")
            )
            response = mw_site.connection.get(url, stream=True)
            api_error = response.headers.get("Mediawiki-Api-Error")
            if api_error is not None:
                if api_error == "download-notfound":
                    # File does not exist
                    file_not_found = True
                elif api_error == "badvalue":
                    # Extension FileApi not installed on the server
                    web_api_failed = True
                elif api_error == "readapidenied":
                    # No read permissions on the file: let the caller renew the
                    # token or log in again
                    response.close()
                    raise mwclient.errors.APIError(
                        "readapidenied",
                        "Permission denied to download " + full_title,
                        None,
                    )

        except mwclient.errors.APIError:
            raise
        except Exception:
            web_api_failed = True
        if file_not_found:
            raise Exception("File does not exist: " + full_title)
        if web_api_failed:
            # fallback: use direct download
            url = mw_site.images[full_title.split(":", 1)[-1]].imageinfo["url"]
            _logger.warning(
                f"Extension FileApi not installed on the server. Fallback: use "
                f"direct download from {url}"
            )
            response = mw_site.connection.get(url, stream=True)

        if response.status_code != 200:
            raise Exception(
                "Download failed. Please note that bot or OAuth logins have in "
                "general no permission for direct downloads. Error: " + response.text
            )

        # See https://stackoverflow.com/questions/16694907/
        #  download-large-file-in-python-with-requests
        response.raw.read = functools.partial(response.raw.read, decode_content=True)
        return response.raw

    class GetPageParam(OswBaseModel):
        titles: Union[str, List[str]]
        """title string or list of title strings of the pages to download"""
        parallel: Optional[bool] = None
        """whether to download the pages in parallel or sequentially
        Defaults to True if more than 5 pages are requested, False otherwise"""
        retries: Optional[int] = 5
        """How often to retry downloading a page if an error occurs"""
        retry_delay_s: Optional[int] = 5
        """Retry delay in seconds"""
        debug: Optional[bool] = False
        """Only has an effect when parallel is True. If True, the messages logged
        while the pages are fetched are written out once the batch has finished.
        If False, only warnings and errors are written out."""
        raise_exception: Optional[bool] = False
        """Whether to raise an exception if an error occurs"""
        raise_warning: Optional[bool] = True
        """Whether to raise a warning if a page does not exist occurs"""
        offline_pages: Optional[Dict[str, "WtPage"]] = None
        """pages to be used offline instead of fetching them from the OSW instance"""

        class Config:
            arbitrary_types_allowed = True  # allows to use WtPage in type hints

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.titles, list):
                self.titles = [self.titles]
            if len(self.titles) > 5 and self.parallel is None:
                self.parallel = True
            if self.parallel is None:
                self.parallel = False

    class GetPageResult(OswBaseModel):
        pages: List["WtPage"]
        """List of pages that have been downloaded"""
        errors: List[Exception]
        """List of errors that occurred while downloading pages"""

        class Config:
            arbitrary_types_allowed = True  # allows to use WtPage in type hints

    @try_and_renew_token
    def get_page(self, param: GetPageParam) -> GetPageResult:
        """Downloads a page or a list of pages from the site.

        Parameters
        ----------
        param:
            GetPageParam object
        """
        max_index = len(param.titles)

        exceptions = []
        pages = []

        def get_page_(title: str, index: int = None):
            retry = 0
            wtpage = None
            while retry < param.retries:
                msg = ""
                if index is not None:
                    msg = f"({index + 1}/{max_index}) "
                try:
                    if param.offline_pages and title in param.offline_pages:
                        wtpage = param.offline_pages[title]
                        wtpage.exists = True
                        msg += "Page loaded from offline pages. "
                    elif self._cache_enabled and title in self._page_cache:
                        wtpage = self._page_cache[title]
                        msg += "Page loaded from cache. "
                    else:
                        wtpage = WtPage(self, title)
                        msg += "Page loaded. "
                        if self._cache_enabled:
                            self._page_cache[title] = wtpage
                    pages.append(wtpage)
                    if not wtpage.exists:
                        if param.raise_warning:
                            _logger.warning(
                                f"Page with title '{title}' does not exist."
                            )
                        # throw argument value exception if page does not exist
                        raise ValueError(f"Page with title '{title}' does not exist.")

                    break
                except Exception as e:
                    exceptions.append(e)
                    msg += str(e)
                    # retry if probably a network error and retry limit not reached
                    if not isinstance(e, ValueError) and retry < param.retries:
                        retry += 1
                        msg = f"Page load failed: '{e}'. Retry ({retry}/{param.retries}). "
                        sleep(5)
                    else:  # last entry -> throw exception
                        retry = param.retries
                        if param.raise_exception:
                            raise
                _logger.info(msg)
            self._clear_cookies()
            return wtpage

        if param.parallel:
            _ = parallelize(get_page_, param.titles, flush_at_end=param.debug)
        else:
            _ = [get_page_(p, i) for i, p in enumerate(param.titles)]

        return self.GetPageResult(pages=pages, errors=exceptions)

    @deprecated("Use get_page instead")
    @try_and_renew_token
    def get_WtPage(self, title: str = None):
        """Creates a new WtPage object for the given title
           and loads the page from the site if the page already exists.
           Deprecated in favor of WtSite.get_page.

        Parameters
        ----------
        title:
            title of the page to load / create

        """
        result = self.get_page(WtSite.GetPageParam(titles=title))
        return result.pages[0]

    class GetPageContentResult(OswBaseModel):
        contents: dict
        """The content of the pages. Keys are page titles, values are
        content dictionaries"""

        class Config:
            arbitrary_types_allowed = True

    @try_and_renew_token
    def get_page_content(self, full_page_titles: List[str]) -> GetPageContentResult:
        get_page_res = self.get_page(WtSite.GetPageParam(titles=full_page_titles))
        contents_dict = {}
        for page in get_page_res.pages:
            title = page.title
            slot_contents = {}
            for slot in SLOTS:
                slot_content = page.get_slot_content(slot)
                if slot_content is not None:
                    slot_contents[slot] = slot_content
            contents_dict[title] = slot_contents

        return WtSite.GetPageContentResult(contents=contents_dict)

    def enable_cache(self):
        """Enables the page cache. If the cache is enabled, pages that have been
        downloaded once are stored in memory and are not downloaded again
        """
        self._cache_enabled = True

    def disable_cache(self):
        """Disables the page cache. If the cache is disabled, pages are downloaded
        every time they are requested
        """
        self._cache_enabled = False

    def get_cache_enabled(self):
        """Returns whether the page cache is enabled

        Returns
        -------
        bool
            whether the page cache is enabled
        """
        return self._cache_enabled

    def clear_cache(self):
        """Clears the page cache. All pages that have been downloaded are removed from
        the cache
        """
        del self._page_cache
        self._page_cache = {}
        del self._jsonld_context_cache
        self._jsonld_context_cache = {}
        del self._jsonld_page_context_cache
        self._jsonld_page_context_cache = {}

    class AllowedFileExtensionsResult(OswBaseModel):
        """The file extensions a wiki accepts and when that list was read"""

        extensions: Optional[List[str]]
        """the accepted extensions, None if the lookup failed"""
        fetched_at: Optional[datetime]
        """when the list was read from the wiki, None if the lookup failed"""

    def get_allowed_file_extensions(
        self, refresh: bool = False
    ) -> AllowedFileExtensionsResult:
        """Returns the file extensions the wiki accepts, from cache if possible

        The list only changes when the wiki configuration changes, so it is
        cached for ALLOWED_FILE_EXTENSIONS_TTL instead of being read on every
        call. A failed lookup is never cached, so the next call retries; a
        failed refresh leaves any previously cached list in place.

        Parameters
        ----------
        refresh:
            if True, bypasses the cache and re-reads the list from the wiki

        Returns
        -------
            an AllowedFileExtensionsResult with the accepted extensions and
            when they were read, or with both fields None if the lookup failed
        """
        cached = getattr(self, "_allowed_file_extensions", None)
        if (
            cached is not None
            and not refresh
            and cached.fetched_at is not None
            and datetime.now() - cached.fetched_at < self.ALLOWED_FILE_EXTENSIONS_TTL
        ):
            return cached
        try:
            result = self.mw_site.api(
                "query", meta="siteinfo", siprop="fileextensions", formatversion=2
            )
            extensions = [
                entry["ext"]
                for entry in result.get("query", {}).get("fileextensions", [])
                if "ext" in entry
            ]
        except Exception:
            # only used to enrich an error message, never worth failing over
            return WtSite.AllowedFileExtensionsResult(extensions=None, fetched_at=None)
        self._allowed_file_extensions = WtSite.AllowedFileExtensionsResult(
            extensions=extensions, fetched_at=datetime.now()
        )
        return self._allowed_file_extensions

    def clear_allowed_file_extensions_cache(self):
        """Clears the cached list of file extensions the wiki accepts

        The next get_allowed_file_extensions() call reads the list from the
        wiki again. Use this when the wiki's upload configuration changed
        within ALLOWED_FILE_EXTENSIONS_TTL.
        """
        self._allowed_file_extensions = None

    def _clear_cookies(self):
        # see https://github.com/mwclient/mwclient/issues/221
        # Iterate a snapshot (list(...)) so mutating the jar mid-loop is safe, and
        # hold the session lock so a peer thread cannot clear/re-login concurrently.
        with self._get_session_lock():
            for cookie in list(self._site.connection.cookies):
                # The session lock does not cover requests' own jar writes:
                # extract_cookies() drops any cookie whose Set-Cookie expiry is in
                # the past, on every response. On py<=3.10 http.cookiejar iterates
                # via a lazy map(dict.get, sorted(keys)), so such a delete makes the
                # snapshot yield None instead of a cookie.
                if cookie is None:
                    continue
                if "PostEditRevision" in cookie.name:
                    try:
                        self._site.connection.cookies.clear(
                            cookie.domain, cookie.path, cookie.name
                        )
                    except KeyError:
                        # already removed between snapshot and delete
                        pass

    class SearchParam(wt.SearchParam):
        pass

    @try_and_renew_token
    def prefix_search(self, text: Union[str, SearchParam]):
        """Send a prefix search request to the site.

        Parameters
        ----------
        text
            The search text or a SearchParam object

        Returns
        -------
            A list of page titles
        """
        return wt.prefix_search(self._site, text)

    @try_and_renew_token
    def content_search(self, text: Union[str, SearchParam]):
        """Send a search request for the text content of pages to the site.

        Parameters
        ----------
        text
            The search text or a SearchParam object

        Returns
        -------
            A list of page titles
        """
        return wt.content_search(self._site, text)

    @try_and_renew_token
    def semantic_search(self, query: Union[str, SearchParam]):
        """Send a swm ask query to the site.

        Parameters
        ----------
        query
            The query text (e. g. "[[Category:Entity]]") or a SearchParam object

        Returns
        -------
            A list of page titles, or, if the SearchParam sets return_json or
            return_meta, one raw result dict or SemanticSearchResult per query.
            See wiki_tools.semantic_search for details.
        """
        return wt.semantic_search(self._site, query)

    class ModifySearchResultsParam(OswBaseModel):
        """Parameter object for modify_search_results method."""

        mode: str
        """The search mode. Either 'prefix' or 'semantic'."""
        query: Union[str, wt.SearchParam]
        """The search query."""
        comment: str = None
        """The comment for the edit."""
        log: bool = False
        """Whether to log changes."""
        dryrun: bool = False
        """if True, no actual changes are made"""
        parallel: Optional[bool] = False
        """If True, processes the search results in parallel."""

    @try_and_renew_token
    def modify_search_results(
        self,
        param: Union[str, ModifySearchResultsParam],
        query: str = None,
        modify_page=None,
        limit=None,
        comment=None,
        log=False,
        dryrun=False,
    ):
        """Modifies the search results of a prefix or semantic search in a callback and
        stores the changes.

        Parameters
        ----------
        param
            ModifySearchResultsParam object. For backwards compatibility, the
            search mode ('prefix' or 'semantic') can be passed directly instead,
            together with the deprecated keyword arguments below.
        query
            Deprecated, use param.query instead. The search query.
        modify_page
            The callback that modifies the pages.
        limit
            query limit, by default None
        comment
            Deprecated, use param.comment instead. edit comment, by default None
        log
            Deprecated, use param.log instead. log changes, by default False
        dryrun
            Deprecated, use param.dryrun instead. if True, no actual changes are
            made, by default False

        Raises
        ------
        ValueError
            If param.query is a SearchParam asking for anything other than page
            titles, meaning return_json or return_meta.
        """
        if not isinstance(param, WtSite.ModifySearchResultsParam):
            param = WtSite.ModifySearchResultsParam(
                mode=param,
                query=query,
                comment=comment,
                log=log,
                dryrun=dryrun,
            )

        # Both searches can be asked for the raw API response, and the semantic
        #  one for SemanticSearchResult objects. This method looks up and edits
        #  a page per result, so it needs the titles themselves. Reject the
        #  other options here rather than failing further down on a dict where
        #  a title is expected
        if isinstance(param.query, wt.SearchParam):
            unsupported = [
                name
                for name in ("return_json", "return_meta")
                if getattr(param.query, name)
            ]
            if unsupported:
                raise ValueError(
                    f"modify_search_results edits a page per search result, so "
                    f"the query must not set {' or '.join(unsupported)}."
                )

        titles = []
        if param.mode == "prefix":
            titles = wt.prefix_search(self._site, param.query)
        elif param.mode == "semantic":
            titles = wt.semantic_search(self._site, param.query)
        if limit:
            titles = titles[0:limit]
        if param.log:
            _logger.debug(f"Found: {titles}")

        def modify_single_result(title: str):
            wtpage = self.get_page(WtSite.GetPageParam(titles=[title])).pages[0]
            modify_page(wtpage)
            if param.log:
                _logger.debug(f"\n======= {title} =======")
                for slot in wtpage._slots:
                    content = wtpage.get_slot_content(slot)
                    # if isinstance(content, dict): content = json.dumps(content)
                    _logger.debug(f"   ==== {title}:{slot} ====   ")
                    _logger.debug(pformat(content))
                    _logger.debug("\n")
            if not param.dryrun:
                wtpage.edit(param.comment)

        if param.parallel:
            _ = parallelize(modify_single_result, titles, flush_at_end=param.log)
        else:
            _ = [modify_single_result(title) for title in titles]

    class UploadPageParam(OswBaseModel):
        """Parameter object for upload_page method."""

        pages: Union["WtPage", List["WtPage"]]
        """A WtPage object or a list of WtPage objects."""
        parallel: Optional[bool] = False
        """If True, uploads the pages in parallel."""
        debug: Optional[bool] = False
        """Only has an effect when parallel is True. If True, the messages logged
        while the pages are uploaded are written out once the batch has finished.
        If False, only warnings and errors are written out."""
        comment: Optional[str] = None
        """Edit comment for the page history, applied to every uploaded page."""

        class Config:
            arbitrary_types_allowed = True

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.pages, list):
                self.pages = [self.pages]
            if len(self.pages) > 5 and self.parallel is None:
                self.parallel = True
            if self.parallel is None:
                self.parallel = False

    @try_and_renew_token
    def upload_page(
        self,
        param: Union[UploadPageParam, "WtPage", List["WtPage"]],
    ) -> None:
        """Uploads a page or a list of pages to the site.

        Parameters
        ----------
        param:
            UploadPageParam object or a WtPage object or a list of WtPage objects.
        """
        if not isinstance(param, WtSite.UploadPageParam):
            param = WtSite.UploadPageParam(pages=param)

        max_index = len(param.pages)

        def upload_page_(page, index: int = None):
            # Before uploading: Check if the page is uploaded to the WtSite that is
            #  defining this method
            if page.wtSite != self:
                raise AssertionError(
                    f"The WtSite in page '{page.title}' and the "
                    f"WtSite from which this method is called from "
                    f"are not matching!"
                )
            page.edit(param.comment)

            if index is None:
                _logger.info(f"Uploaded page to {page.get_url()}.")
            else:
                _logger.info(
                    f"({index + 1}/{max_index}): Uploaded page to {page.get_url()}."
                )

        if param.parallel:
            _ = parallelize(upload_page_, param.pages, flush_at_end=param.debug)
        else:
            _ = [upload_page_(p, i) for i, p in enumerate(param.pages)]

    class CopyPagesParam(OswBaseModel):
        """Configuration to copy several page"""

        source_site: "WtSite"
        """The source site to copy the pages from"""
        existing_pages: Union[str, List[str]]
        """The full page title of the pages on the source site"""
        overwrite: Optional[bool] = False
        """If true, pages will be overwritten if they already exists on the target
        site"""
        parallel: Optional[bool] = None
        """If true, uploads the pages in parallel."""
        comment: Optional[str] = None
        """Edit comment for the page history. If set to none, will be replaced with
        '[bot edit] Copied from {source_site.host}'."""

        class Config:
            arbitrary_types_allowed = True

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.existing_pages, list):
                self.existing_pages = [self.existing_pages]
            if len(self.existing_pages) > 5 and self.parallel is None:
                self.parallel = True
            if self.parallel is None:
                self.parallel = False

    @try_and_renew_token
    def copy_pages(self, param: CopyPagesParam):
        """Copies pages from a source site to this (target) site."""

        def copy_single_page(content_dict: dict):
            title = next(iter(content_dict.keys()))
            wtpage = WtPage(wtSite=self, title=title)
            return wtpage.copy(
                config=WtPage.CopyPageConfig(
                    source_site=param.source_site,
                    existing_page=title,
                    overwrite=param.overwrite,
                    comment=param.comment,
                )
            )

        page_contents = param.source_site.get_page_content(param.existing_pages)
        content_list = [{key: value} for key, value in page_contents.contents.items()]

        if param.parallel:
            return ut.parallelize(
                copy_single_page,
                content_list,
                flush_at_end=True,
            )
        else:
            return [copy_single_page(content) for content in content_list]

    class DeletePageParam(OswBaseModel):
        page: Union["WtPage", List["WtPage"], str, List[str]]
        comment: Optional[str] = None
        debug: Optional[bool] = True
        """Only has an effect when parallel is True. If True, the messages logged
        while the pages are deleted are written out once the batch has finished.
        If False, only warnings and errors are written out. Deleting logs only
        warnings at present, so the flag currently changes nothing."""
        parallel: Optional[bool] = None
        """If true, processes the pages in parallel."""

        class Config:
            arbitrary_types_allowed = True

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.page, list):
                self.page = [self.page]
            if not self.comment:
                self.comment = "Deleted via osw-python"
            if len(self.page) > 5 and self.parallel is None:
                self.parallel = True

    @try_and_renew_token
    def delete_page(
        self,
        param: Union["WtPage", List["WtPage"], str, List[str], DeletePageParam],
        comment: str = None,
    ):
        """Deletes a page or a list of pages from the site.

        Parameters
        ----------
        param:
            DeletePageParam object
        comment:
            The comment to leave when deleting the page
        """
        if not isinstance(param, WtSite.DeletePageParam):
            param = WtSite.DeletePageParam(page=param)
        if comment:
            param.comment = comment

        # fetch token in case we need to resolve string titles to page objects
        # Note: Not sure if this is still necessary
        if any(isinstance(page, str) for page in param.page):
            self._site.tokens["csrf"] = self._site.get_token("csrf")

        def delete_single_page(page_: Union["WtPage", MwPage], comment: str):
            if isinstance(page_, str):
                try:
                    page_ = self._site.pages[page_]
                except Exception as e:
                    _logger.warning(
                        f"Page '{page_}' could not be added to the list of "
                        f"to-be-deleted pages. The following Exception occurred:\n{e}"
                    )
            try:
                if isinstance(page_, WtPage):
                    return page_.delete(comment=comment)
                return page_.delete(reason=comment)
            except Exception as e:
                _logger.warning(
                    f"Page '{page_}' could not be deleted. "
                    f"The following Exception occurred:\n{e}"
                )

        if param.parallel:
            return ut.parallelize(
                delete_single_page,
                param.page,
                comment=param.comment,
                flush_at_end=param.debug,
            )
        else:
            return [delete_single_page(page, param.comment) for page in param.page]

    class CreatePagePackageParam(OswBaseModel):
        """Parameter object for create_page_package method."""

        config: package.PagePackageConfig
        """Configuration object for the page package."""
        dump_config: Optional["WtPage.PageDumpConfig"] = None
        """Configuration object for the page dump"""
        debug: Optional[bool] = True
        """If True, debug messages will be logged."""
        parallel: Optional[bool] = None
        """If true, processes the pages in parallel."""
        offline_pages: Optional[Dict[str, "WtPage"]] = None
        """A dictionary of pages that are already loaded. Pages in this dictionary
        will not be fetched again."""

        class Config:
            arbitrary_types_allowed = True

    @try_and_renew_token
    def create_page_package(self, param: CreatePagePackageParam):
        """Create a page package, which is a locally stored collection of wiki pages
        and their slots, based on a configuration object.

        Parameters:
        -----------
        param:  CreatePagePackageParam
        """

        debug = param.debug
        dump_config = param.dump_config
        config = param.config

        # Clear the content directory
        if config.clear_content_dir:
            try:
                if debug:
                    _logger.debug(f"Delete dir '{config.content_path}'")
                if os.path.exists(config.content_path):
                    shutil.rmtree(config.content_path)
            except OSError as e:
                if debug:
                    _logger.error(f"{e.filename} - {e.strerror}.")
        # Create a dump config
        if dump_config is None:
            dump_config = WtPage.PageDumpConfig(
                target_dir=config.content_path,
                skip_slot_suffix_for_main=config.skip_slot_suffix_for_main,
            )
        else:
            dump_config.target_dir = config.content_path
            dump_config.skip_slot_suffix_for_main = config.skip_slot_suffix_for_main

        bundle: package.PagePackageBundle = config.bundle
        added_titles = []  # keep track of added pages, prevent duplicates

        if config.name not in bundle.packages:
            _logger.error(f"package {config.name} does not exist in bundle")
            return
        if not bundle.packages[config.name].pages:
            bundle.packages[config.name].pages = []
        # remove duplicates while keeping order
        added_titles = list(dict.fromkeys(config.titles))
        titles_to_fetch = added_titles.copy()

        pages = []
        if param.offline_pages is not None:
            pages.extend(
                param.offline_pages[title]
                for title in added_titles
                if title in param.offline_pages
            )
            titles_to_fetch = list(
                set(titles_to_fetch) - set(param.offline_pages.keys())
            )

        if len(titles_to_fetch) > 0:
            pages.extend(
                self.get_page(
                    WtSite.GetPageParam(titles=titles_to_fetch, parallel=param.parallel)
                ).pages
            )

        # get_page appends in completion order when fetching in parallel, so the
        # page that claims a file referenced by several pages would vary between
        # runs. Restore the configured order.
        title_rank = {title: rank for rank, title in enumerate(added_titles)}
        pages.sort(key=lambda p: (title_rank.get(p.title, len(title_rank)), p.title))

        added_file_titles = []
        page_dumps = {}
        page_files = {}

        for page in pages:
            # Appends an item of type: package.PagePackagePage:
            page_dumps[page.title] = page.dump(dump_config)
            if config.include_files:
                referenced_file_pages = page.find_file_page_refs_in_slots()
                if debug and len(referenced_file_pages) > 0:
                    _logger.debug(
                        f"File pages referenced in {page.title}: {referenced_file_pages}"
                    )
                if param.config.ignore_titles is not None:
                    included_file_pages = list(
                        set(referenced_file_pages) - set(param.config.ignore_titles)
                    )
                    # print ignored files
                    ignored_files_pages = list(
                        set(referenced_file_pages) - set(included_file_pages)
                    )
                    if debug and len(ignored_files_pages) > 0:
                        _logger.debug(f"Ignored: {ignored_files_pages}")
                    referenced_file_pages = included_file_pages
                # find those files that are not already in the package. sorted()
                # because the set difference and find_file_page_refs_in_slots
                # both return an order that varies between runs
                page_files[page.title] = sorted(
                    set(referenced_file_pages) - set(added_file_titles)
                )
                added_file_titles = list(set(added_file_titles + referenced_file_pages))

        file_dumps = {}

        if len(added_file_titles) > 0:
            file_titles_to_fetch = added_file_titles.copy()
            file_pages = []
            if param.offline_pages is not None:
                file_pages.extend(
                    param.offline_pages[title]
                    for title in added_file_titles
                    if title in param.offline_pages
                )
                file_titles_to_fetch = list(
                    set(added_file_titles) - set(param.offline_pages.keys())
                )
            if len(file_titles_to_fetch) > 0:
                file_pages = self.get_page(
                    WtSite.GetPageParam(
                        titles=file_titles_to_fetch, parallel=param.parallel
                    )
                ).pages
            for file_page in file_pages:
                if not file_page.exists:
                    continue
                # ToDo: Make this parallel as well
                file_dumps[file_page.title] = file_page.dump(dump_config)

        # bring it all together
        for page_title in added_titles:
            if page_title in page_dumps:
                bundle.packages[config.name].pages.append(page_dumps[page_title])
            if page_title in page_files:
                for file_title in page_files[page_title]:
                    if file_title in file_dumps:
                        bundle.packages[config.name].pages.append(
                            file_dumps[file_title]
                        )

        # bundle.packages[config.name].pages.sort(key=lambda x: x.urlPath)

        content = bundle.json(exclude_none=True, indent=4, ensure_ascii=False)
        # This will create the JSON (e.g., package.json) with the PagePackageConfig,
        #  which contains the PagePackageBundle
        file_name = f"{config.config_path}"
        with open(file_name, "w", encoding="utf-8") as f:
            f.write(content)

    class ReadPagePackageParam(OswBaseModel):
        """Parameter type of read_page_package."""

        storage_path: Union[str, Path]
        """The path to the directory where the page package is stored."""
        packages_info_file_name: Optional[Union[str, Path]] = None
        """The name of the file that contains the page package information. If not
            specified, the default value 'packages.json' is used."""
        selected_slots: Optional[List[str]] = None
        """A list of slots that should be read. If None, all slots are read."""
        debug: Optional[bool] = False
        """If True, debug information is logged."""
        offline: Optional[bool] = True
        """Skip reading the page content from the webserver
        before reading the local content, if True."""
        strict: bool = False
        """If True, a slot file or binary that packages.json lists but that is
        missing raises FileNotFoundError, a path that resolves outside
        'storage_path' raises ValueError and a missing packages info file raises
        FileNotFoundError (no fallback to another JSON file). Both messages name
        the relative path from packages.json. The url encoded slot paths are decoded
        before they are looked up. If False, missing files are skipped and the
        fallback is used."""

    class ReadPagePackageResult(OswBaseModel):
        """Return type of read_page_package."""

        package_bundle: package.PagePackageBundle
        pages: List["WtPage"]
        """A list of WtPage objects."""
        file_paths: Dict[str, Path] = {}
        """The local path of the binary of each File page, keyed by the full page
        title. Holds only pages whose 'fileURLPath' points to an existing file."""

        class Config:
            arbitrary_types_allowed = True

    @try_and_renew_token
    def read_page_package(self, param: ReadPagePackageParam) -> ReadPagePackageResult:
        """Read a page package, which is a locally stored collection of wiki pages and
        their slots' content.

        The content model of a slot is the suffix of its file, the inverse of
        slot_file_name: 'lua' stands for Scribunto, and a file without suffix gets
        the default model of the slot. Files with the suffix 'json' are parsed,
        all other files are read as text.

        Parameters
        ----------
        param: ReadPagePackageParam

        Returns
        -------
        result: ReadPagePackageResult
        """
        # map params
        storage_path = param.storage_path
        packages_info_file_name = param.packages_info_file_name
        selected_slots = param.selected_slots
        debug = param.debug
        strict = param.strict
        # Test arguments / set default value
        if not os.path.exists(storage_path):
            raise FileNotFoundError(f"Storage path '{storage_path}' does not exist.")
        if not isinstance(storage_path, Path):
            storage_path = Path(storage_path)
        if packages_info_file_name is None:
            packages_info_file_name = "packages.json"
        # Get top level content of storage path
        top_level_content = ut.list_files_and_directories(
            search_path=storage_path, recursive=False
        )
        # Try to find packages info file in storage path
        pi_fp = os.path.join(storage_path, packages_info_file_name)
        # Check if packages info file exists in storage path, otherwise use fallback
        #  option or raise error
        if os.path.exists(pi_fp) and os.path.isfile(pi_fp):
            if debug:
                _logger.debug(f"Found packages info file at '{pi_fp}'.")
        elif strict:
            raise FileNotFoundError(
                f"Packages info file '{packages_info_file_name}' not found."
            )
        else:
            if debug:
                _logger.debug(
                    f"Did not find packages info file at '{pi_fp}'. Trying default "
                    f"'packages.json'."
                )
            top_level_json_files = [
                f
                for f in top_level_content["files"]
                if f.is_file() and str(f).endswith(".json")
            ]
            json_in_top_level = ut.file_in_paths(
                paths=top_level_json_files, file_name="packages.json"
            )
            if json_in_top_level["found"]:
                pi_fp = json_in_top_level["file path"]
            elif len(top_level_json_files) > 0:
                if debug:
                    _logger.debug(
                        f"Found JSON files: {top_level_json_files}. Using first one."
                    )
                pi_fp = top_level_json_files[0]
            else:
                raise FileNotFoundError(
                    f"Error: No JSON files found in '{storage_path}'."
                )
        # Read packages info file
        with open(pi_fp, encoding="utf-8") as f:
            try:
                packages_json = json.load(f)
            except json.JSONDecodeError as e:
                raise json.JSONDecodeError(
                    f"Malformed JSON in '{pi_fp}': {e.msg}", e.doc, e.pos
                ) from e
        if strict and not (
            isinstance(packages_json, dict)
            and isinstance(packages_json.get("packages"), dict)
        ):
            raise ValueError(f"'{packages_info_file_name}' has no 'packages' entry.")
        # Assume that the pages files are located in the subdir
        storage_path_content = ut.list_files_and_directories(
            search_path=storage_path, recursive=True
        )
        sub_dirs = top_level_content["directories"]
        if len(sub_dirs) == 0:
            # No subdirectories found, assume that the pages files are located in the
            #  top level
            sub_dirs = [storage_path]

        # if subdirs are namespaces, skip them as well
        if any(
            d.name in ["Category", "Item", "File", "Module", "JsonSchema"]
            for d in ut.list_files_and_directories(
                search_path=storage_path, recursive=False
            )["directories"]
        ):
            sub_dirs = [storage_path]

        def get_slot_content(
            parent_dir: List[Union[str, Path]],
            url_path: str,
            files_in_storage_path: List[Path],
            slot_key: Optional[str] = None,
        ) -> Union[str, Dict]:
            if strict:
                # WtPage.dump writes slot paths url encoded
                url_path = urllib.parse.unquote(url_path)
            found_empty = False
            for pdir in parent_dir:
                check_inside(pdir, url_path)
                slot_path = pdir / url_path
                if slot_path in files_in_storage_path:
                    try:
                        with open(slot_path, encoding="utf-8") as f:
                            file_content = f.read()
                    except UnicodeDecodeError:
                        if not strict:
                            raise
                        raise ValueError(
                            f"'{url_path}' (slot '{slot_key}') is not UTF-8 text."
                        ) from None
                    # Makes sure not to open an empty file with json
                    if len(file_content) > 0:
                        if url_path.endswith(".json"):
                            with open(slot_path, encoding="utf-8") as f:
                                try:
                                    slot_data = json.load(f)
                                except json.JSONDecodeError as e:
                                    raise json.JSONDecodeError(
                                        f"Malformed JSON in '{slot_path}': {e.msg}",
                                        e.doc,
                                        e.pos,
                                    ) from e
                            return slot_data
                        # WtPage.dump names slot files after the content model
                        #  (wikitext, lua for Scribunto, css, javascript, ...),
                        #  so every suffix other than .json is text content.
                        return file_content
                    found_empty = True
            if strict and not found_empty:
                raise FileNotFoundError(
                    f"The package lists '{url_path}', which does not exist in the "
                    f"directory."
                )

        def find_package_file(
            parent_dir: List[Union[str, Path]],
            url_path: str,
            files_in_storage_path: List[Path],
        ) -> Optional[Path]:
            for pdir in parent_dir:
                check_inside(pdir, url_path)
                file_path = Path(pdir) / url_path
                if file_path in files_in_storage_path:
                    return file_path
            return None

        def check_inside(parent: Path, url_path: str):
            """In strict mode: raise ValueError if 'url_path' leaves storage_path."""
            if not strict:
                return
            root = storage_path.resolve()
            resolved = (Path(parent) / url_path).resolve()
            if resolved != root and root not in resolved.parents:
                raise ValueError(f"'{url_path}' points outside the package directory.")

        def set_slot(page_obj: "WtPage", slot_key: str, url_path: str, content):
            """Set the content and the content model given by the file suffix."""
            suffix = Path(url_path).suffix[1:]
            if suffix == "lua":
                content_model = "Scribunto"
            elif suffix:
                content_model = suffix
            else:
                content_model = SLOTS.get(slot_key, {}).get("content_model")
            if content_model is not None:
                if slot_key in page_obj._slots:
                    page_obj._content_model[slot_key] = content_model
                elif slot_key in SLOTS:
                    page_obj.create_slot(slot_key, content_model)
            page_obj.set_slot_content(slot_key=slot_key, content=content)

        # Create WtPage objects
        pages = []
        file_paths = {}
        for _package_name, package_dict in packages_json["packages"].items():
            for page in package_dict["pages"]:
                if (
                    strict
                    and page["namespace"]
                    not in package.NAMESPACE_CONST_TO_NAMESPACE_MAPPING
                ):
                    raise ValueError(
                        f"Package page '{page.get('name')}' has an unknown "
                        f"namespace {page['namespace']!r} in "
                        f"'{packages_info_file_name}'."
                    )
                namespace = package.NAMESPACE_CONST_TO_NAMESPACE_MAPPING[
                    page["namespace"]
                ]
                name = page["name"]
                # Create the WtPage object
                page_obj = WtPage(
                    wtSite=self, title=f"{namespace}:{name}", do_init=not param.offline
                )
                if selected_slots is None:
                    _selected_slots = dict(page["slots"])
                    # default to "main" if no slots are selected
                    if len(_selected_slots.keys()) == 0:
                        _selected_slots = {"main": ""}
                else:
                    _selected_slots = {
                        slot_name: slot_dict
                        for slot_name, slot_dict in page["slots"].items()
                        if slot_name in selected_slots
                    }
                # WtPage.dump stores the main slot in urlPath, not in slots
                if page.get("urlPath") and (
                    selected_slots is None or "main" in selected_slots
                ):
                    _selected_slots.setdefault("main", "")
                for slot_name, slot_dict in _selected_slots.items():
                    if slot_name == "main":
                        # Main slot is special
                        if strict and not page.get("urlPath"):
                            # a page without a main file has no main content
                            continue
                        slot_content = get_slot_content(
                            parent_dir=sub_dirs,
                            url_path=page["urlPath"],
                            files_in_storage_path=storage_path_content["files"],
                            slot_key="main",
                        )
                        if slot_content is not None:
                            set_slot(page_obj, "main", page["urlPath"], slot_content)
                    else:
                        if strict and not slot_dict.get("urlPath"):
                            raise ValueError(
                                f"Slot '{slot_name}' of '{namespace}:{name}' has no "
                                f"urlPath in '{packages_info_file_name}'."
                            )
                        slot_content = get_slot_content(
                            parent_dir=sub_dirs,
                            url_path=slot_dict["urlPath"],
                            files_in_storage_path=storage_path_content["files"],
                            slot_key=slot_name,
                        )
                        if slot_content is not None:
                            set_slot(
                                page_obj, slot_name, slot_dict["urlPath"], slot_content
                            )
                if strict and not page.get("urlPath"):
                    # no main file: drop the empty main slot a new WtPage has
                    for slot_dict in (
                        page_obj._slots,
                        page_obj._slots_changed,
                        page_obj._content_model,
                    ):
                        slot_dict.pop("main", None)
                file_url_path = page.get("fileURLPath")
                if file_url_path:
                    file_path = find_package_file(
                        parent_dir=sub_dirs,
                        url_path=file_url_path,
                        files_in_storage_path=storage_path_content["files"],
                    )
                    if file_path is None and strict:
                        raise FileNotFoundError(
                            f"The package lists '{file_url_path}', which does not "
                            f"exist in the directory."
                        )
                    if file_path is None:
                        _logger.warning(
                            f"File '{file_url_path}' of page '{page_obj.title}' "
                            f"not found in '{storage_path}'."
                        )
                    else:
                        file_paths[page_obj.title] = file_path
                pages.append(page_obj)
        return WtSite.ReadPagePackageResult(
            package_bundle=package.PagePackageBundle(**packages_json),
            pages=pages,
            file_paths=file_paths,
        )

    class UploadPagePackageParam(OswBaseModel):
        """Parameter class for upload_page_package method."""

        storage_path: Optional[Union[str, Path]] = None
        """The path to the storage directory.
        If 'storage_path' is not given, 'pages' must be given."""
        pages: Optional[List["WtPage"]] = None
        """A list of WtPage objects.
        If 'pages' is not given, 'storage_path' must be given. If 'pages' is
        given, only the slots are written: file binaries are uploaded only when
        the pages are read from 'storage_path'."""
        debug: Optional[bool] = False
        """If True, logs debug information."""

        class Config:
            arbitrary_types_allowed = True

    @try_and_renew_token
    def upload_page_package(self, param: UploadPagePackageParam):
        """Uploads a page package to the wiki defined by a list of WtPage objects or
        a storage path. With a storage path, the binary of each File page is
        uploaded before the slots of that page are written.

        Parameters
        ----------
        param : UploadPagePackageParam

        """
        storage_path = param.storage_path
        pages = param.pages
        debug = param.debug

        if storage_path is None and pages is None:
            raise ValueError(
                "Error: If 'storage_path' is not given, 'pages' must be given."
            )
        file_paths = {}
        if pages is None:
            read_result = self.read_page_package(
                WtSite.ReadPagePackageParam(storage_path=storage_path, debug=debug)
            )
            pages = read_result.pages
            file_paths = read_result.file_paths
        for page in pages:
            file_path = file_paths.get(page.title)
            if file_path is not None:
                self._upload_file_binary(page.title, file_path)
            page.edit()

    def _upload_file_binary(self, title: str, file_path: Path):
        """Uploads the binary of a File page and raises unless MediaWiki stored it"""
        # Imported here: osw.controller.file.wiki imports this module
        from osw.controller.file.wiki import assert_upload_success

        with open(file_path, "rb") as f:
            result = self.mw_site.upload(
                file=f, filename=title.split(":", 1)[-1], ignore=True
            )
        assert_upload_success(result, title, self.mw_site.host)

    @try_and_renew_token
    def get_file_pages(self, limit: int = 1000000) -> List[str]:
        """Get all file pages in the wiki"""
        full_page_titles = wt.prefix_search(
            site=self._site,
            text=wt.SearchParam(query="File:", debug=False, limit=limit),
        )
        return full_page_titles

    @try_and_renew_token
    def get_file_info_and_usage(
        self,
        page_titles: Union[str, List[str], SearchParam],
    ) -> list:
        """Get the file info and usage for one or more file pages.

        Parameters
        ----------
        page_titles:
            One or more full page titles of file pages or wiki_tools.SearchParam.

        Returns
        -------
        result:
            Dictionary with page titles as keys and nested dictionary with keys 'info'
            and 'usage'.
        """
        if isinstance(page_titles, str):
            title = wt.SearchParam(query=[page_titles], debug=False, parallel=True)
        elif isinstance(page_titles, list):
            title = wt.SearchParam(query=page_titles, debug=False, parallel=True)
        else:  # SearchParam
            title = page_titles
        return wt.get_file_info_and_usage(site=self._site, title=title)

    def get_prefix_dict(self):
        """Returns a dictionary with the custom prefixes used in osl"""
        prefix_dict = {
            "Property": "https://{domain}/id/Property-3A",
            "File": "https://{domain}/id/File-3A",
            "Category": "https://{domain}/id/Category-3A",
            "Item": "https://{domain}/id/Item-3A",
            "wiki": "https://{domain}/id/",
        }
        for prefix in prefix_dict:
            prefix_dict[prefix] = prefix_dict[prefix].replace(
                "{domain}", self._site.host
            )
        return prefix_dict

    def get_jsonld_context_prefixes(self):
        """Returns a dictionary with the custom prefixes used in osl for jsonld context"""
        context = {}
        for prefix, iri in self.get_prefix_dict().items():
            context[prefix] = {
                "@id": iri,
                "@prefix": True,
            }
        return context

    class JsonLdContextLoaderParams(OswBaseModel):
        prefer_external_vocal: Optional[bool] = True
        """Whether to prefer external vocabularies (e.g. skos, schema, etc.)
        over the local properties (Namespace 'Property:')"""
        offline_pages: Optional[Dict[str, "WtPage"]] = None
        """A dictionary of pages that are already loaded. Pages in this dictionary
        will not be fetched again."""

        class Config:
            arbitrary_types_allowed = True

    def _replace_jsonld_context_mapping(
        self, context: Union[str, list, dict], config: JsonLdContextLoaderParams
    ):
        """
        interate over a jsonld context
        set <prefix> to the value of <prefix>* if not set yet
        handle string, list and dict values
        handle mappings direct to iri as well as
        {"@id": "http://example.org/property", @type": "@id"} and scoped contexts
        the given context is not modified: dicts are copied before rewriting
        values of an unhandled type are returned unchanged
        """
        if isinstance(context, str):
            return context
        if isinstance(context, list):
            return [self._replace_jsonld_context_mapping(e, config) for e in context]
        if not isinstance(context, dict):
            return context
        context = deepcopy(context)
        context_iter = context.copy()
        for key in context_iter:
            value = context[key]
            if key == "wiki":
                context[key] = f"https://{self._site.host}/id/"
                # print(f"apply https://{self._site.host}/id/ to {key}")
            if isinstance(value, str):
                base_key = key.split("*")[0]
                if base_key not in context:
                    context[base_key] = value
                    # print(f"apply {key} to {base_key}")
                if config.prefer_external_vocal is False:
                    base_mapping = context[base_key]
                    if isinstance(base_mapping, dict):
                        base_mapping = base_mapping["@id"]
                    mapping = value
                    if mapping.startswith("Property:") and not base_mapping.startswith(
                        "Property:"
                    ):
                        context[base_key] = value
                        # print(f"apply {key} to {base_key}")
            elif isinstance(value, list):
                context[key] = [
                    self._replace_jsonld_context_mapping(e, config) for e in value
                ]
            elif isinstance(value, dict):
                if "@id" in value:
                    base_key = key.split("*")[0]
                    if base_key not in context:
                        context[base_key] = value
                        # print(f"apply {key} to {base_key}")
                    if config.prefer_external_vocal is False:
                        base_mapping = context[base_key]
                        if isinstance(base_mapping, dict):
                            base_mapping = base_mapping["@id"]
                        mapping = value["@id"]
                        if mapping.startswith(
                            "Property:"
                        ) and not base_mapping.startswith("Property:"):
                            context[base_key] = value
                            # print(f"apply {key} to {base_key}")
                elif "@context" in value:
                    context[key] = self._replace_jsonld_context_mapping(
                        value["@context"], config
                    )
        return context

    @try_and_renew_token
    def get_jsonld_context_loader(self, params: JsonLdContextLoaderParams = None):
        if params is None:
            params = self.JsonLdContextLoaderParams()

        """to overwrite the default jsonld document loader to load
        relative context from the osl"""

        def loader(url, options=None):
            if options is None:
                options = {}
            # print("Requesting", url)
            if "/wiki/" in url:
                title = url.split("/wiki/")[-1].split("?")[0]
                page = self.get_page(
                    WtSite.GetPageParam(
                        titles=[title], offline_pages=params.offline_pages
                    )
                ).pages[0]
                if "JsonSchema:" in title:
                    schema = page.get_slot_content("main")
                else:
                    schema = page.get_slot_content("jsonschema")
                if isinstance(schema, str):
                    schema = json.loads(schema)
                schema["@context"] = self._replace_jsonld_context_mapping(
                    schema["@context"], params
                )

                doc = {
                    "contentType": "application/json",
                    "contextUrl": None,
                    "documentUrl": url,
                    "document": schema,
                }
                # print("Loaded", doc)
                return doc

            else:
                requests_loader = (
                    pyld.documentloader.requests.requests_document_loader()
                )
                return requests_loader(url, options)

        return loader

    def _merge_jsonld_context(
        self,
        title: str,
        prefer_external_vocabulary: bool,
        max_depth: int,
        merged: dict,
        seen: set,
    ) -> None:
        """Merge one page's own JSON-LD context mappings into ``merged``, then
        recurse into its parents.

        Parameters
        ----------
        title:
            Full page title (``Category:...`` or ``JsonSchema:...``) to read.
        prefer_external_vocabulary:
            Passed through to ``JsonLdContextLoaderParams.prefer_external_vocal``
            when resolving the ``<key>*`` convention for this page.
        max_depth:
            Remaining recursion depth. Recursion stops once this reaches 0, to
            guard against a cycle.
        merged:
            Dictionary that the resolved mappings are merged into, in place.
            Parents are merged before the current page, so a child overrides a
            parent.
        seen:
            Titles already visited. Stops the same page being merged twice,
            which also breaks a cycle.

        Returns
        -------
        None
            The result is written into ``merged`` in place.
        """
        if max_depth <= 0 or title in seen:
            return
        seen.add(title)

        cache_key = (title, prefer_external_vocabulary)
        if cache_key not in self._jsonld_page_context_cache:
            own = {}
            parents = []
            try:
                page = self.get_page(WtSite.GetPageParam(titles=[title])).pages[0]
                schema = None
                if page.exists:
                    if "JsonSchema:" in title:
                        schema = page.get_slot_content("main")
                    else:
                        schema = page.get_slot_content("jsonschema")
            except Exception as exc:
                # get_page retries 5 times with sleep(5) in between before it
                # raises, so a wiki that cannot serve this page would pay that
                # delay again on every call; cache the failure as an empty
                # result instead.
                _logger.warning(
                    f"Could not read the JSON-LD context of '{title}': {exc}"
                )
                schema = None
            if isinstance(schema, str):
                schema = json.loads(schema)
            if isinstance(schema, dict):
                params = WtSite.JsonLdContextLoaderParams(
                    prefer_external_vocal=prefer_external_vocabulary
                )
                context = self._replace_jsonld_context_mapping(
                    deepcopy(schema.get("@context")), params
                )
                entries = context if isinstance(context, list) else [context]
                for entry in entries:
                    if isinstance(entry, str):
                        parents.append(entry)
                    elif isinstance(entry, dict):
                        own.update(entry)
                # A category usually names its parent in both @context and
                # allOf, and following both means a schema that inherits only
                # through allOf still contributes its parent's mappings.
                # Duplicates are harmless because `seen` stops the second
                # visit.
                for ref in schema.get("allOf", []):
                    if isinstance(ref, dict) and ref.get("$ref"):
                        parents.append(ref["$ref"])
            self._jsonld_page_context_cache[cache_key] = (own, parents)

        own, parents = self._jsonld_page_context_cache[cache_key]

        for ref in parents:
            parent_title = ref.split("/wiki/")[-1].split("?")[0]
            if parent_title.startswith("Category:") or parent_title.startswith(
                "JsonSchema:"
            ):
                self._merge_jsonld_context(
                    parent_title,
                    prefer_external_vocabulary,
                    max_depth - 1,
                    merged,
                    seen,
                )

        merged.update(deepcopy(own))

    def get_jsonld_context(
        self,
        category: str,
        prefer_external_vocabulary: bool = False,
        max_depth: int = 10,
    ) -> dict:
        """Resolve a category's effective JSON-LD ``@context`` across its
        parent chain.

        A category declares only its own mappings in its ``jsonschema`` slot
        and points at its parent with a URL entry in ``@context``, so the
        effective context of e.g. ``Category:Task`` is spread over Task,
        Process, Item and Entity. Levels are merged parent first, so a child
        overrides a parent. Each level passes through
        ``_replace_jsonld_context_mapping``, which applies the ``<key>*``
        convention, so ``label`` maps to ``skos:prefLabel`` while the wiki
        property sits under ``label*``.

        A shared ancestor reached by two different paths is merged once, at
        the first position it is reached, which is correct for the linear
        chains OSL uses.

        Parameters
        ----------
        category:
            Full page title of the category, e.g.
            ``Category:OSWc5d4829ed2744a219ba027171c75fa1d``.
        prefer_external_vocabulary:
            Whether to prefer a mapping to an external vocabulary (e.g.
            ``skos``, ``schema``) over one in the wiki's own ``Property:``
            namespace. Pass False, the default, to get the wiki's own
            ``Property:`` mappings, which is what a Semantic MediaWiki query
            needs.
        max_depth:
            Maximum number of levels to follow up the parent chain. Guards
            against a cycle.

        Returns
        -------
        dict
            The merged ``@context`` mapping. Always a copy of the cached
            value, so a caller cannot corrupt the cache by mutating the
            result.
        """
        cache_key = (category, prefer_external_vocabulary, max_depth)
        if cache_key not in self._jsonld_context_cache:
            merged = {}
            self._merge_jsonld_context(
                category, prefer_external_vocabulary, max_depth, merged, set()
            )
            self._jsonld_context_cache[cache_key] = merged
        return deepcopy(self._jsonld_context_cache[cache_key])

    def get_smw_property_map(
        self, category: str, max_depth: int = 10
    ) -> Dict[str, str]:
        """Derive the Semantic MediaWiki property names for a category's
        fields.

        The mapping is derived from the merged ``@context`` (see
        ``get_jsonld_context``), so it follows what the wiki currently
        declares instead of a hardcoded table. Only fields mapped into the
        ``Property:`` namespace appear in the result, so prefix declarations
        and fields mapped only to an external vocabulary are excluded. The
        returned property names carry no ``Property:`` prefix, which is the
        form a Semantic MediaWiki ``ask`` query expects.

        The mapping is one-way and cannot be inverted, because several JSON
        fields may share one property, for example ``related_to`` and
        ``related_to_project`` both map to ``IsRelatedTo``.

        Parameters
        ----------
        category:
            Full page title of the category.
        max_depth:
            Maximum number of levels to follow up the parent chain. Passed
            through to ``get_jsonld_context``.

        Returns
        -------
        Dict[str, str]
            Mapping of JSON field name to Semantic MediaWiki property name,
            without the ``Property:`` prefix.
        """
        context = self.get_jsonld_context(
            category, prefer_external_vocabulary=False, max_depth=max_depth
        )
        result: Dict[str, str] = {}
        for field, entry in context.items():
            iri = entry.get("@id") if isinstance(entry, dict) else entry
            if isinstance(iri, str) and iri.startswith("Property:"):
                result[field] = iri[len("Property:") :]
        return result


class WtPage:
    """A wrapper class of mwclient.page, mainly to provide multi-slot page handling"""

    def __init__(self, wtSite: WtSite = None, title: str = None, do_init: bool = True):
        """Creates a new WtPage object for the given title and loads the page from the
        site if the page already exists.

        Parameters
        ----------
        wtSite
            The instance site object, by default None
        title
            the page title, by default None
        do_init
            whether to initialize the page, by default True
        """
        self.wtSite = wtSite
        self.title = title

        self._original_content = ""
        self.changed: bool = False
        self._dict = []  # todo: named dict but is of type list
        self._slots: Dict[str, Union[str, dict]] = {"main": ""}
        self._slots_changed: Dict[str, bool] = {"main": False}
        self._content_model: Dict[str, str] = {"main": "wikitext"}

        if do_init:
            self.init()
        else:
            self.exists = False  # actually this is unknown

    def init(self):
        """Initializes the page by loading the content and meta data from the site"""
        # inits the mwclient object - triggers an API call
        self._page = self.wtSite.mw_site.pages[self.title]
        self.exists = self._page.exists

        if self.exists:
            self._original_content = self._page.text()
            # multi content revisions
            # second API call - ToDo: combine / replace with first call
            rev = self.wtSite.mw_site.api(
                "query",
                prop="revisions",
                titles=self.title,
                rvprop="ids|timestamp|flags|comment|user|content|contentmodel|roles|"
                "slotsize|slotsha1",
                rvslots="*",
                rvlimit="1",
                format="json",
            )
            for page_id in rev["query"]["pages"]:
                page = rev["query"]["pages"][page_id]
                if page["title"].replace(" ", "_") == self.title.replace(" ", "_"):
                    for revision in page["revisions"]:
                        self._current_revision = revision
                        if "slots" in revision:
                            for slot_key in revision.get("slots", {}):
                                self._slots[slot_key] = revision["slots"][slot_key]["*"]
                                self._content_model[slot_key] = revision["slots"][
                                    slot_key
                                ]["contentmodel"]
                                self._slots_changed[slot_key] = False
                                # self._slots_sha1[slot_key] = \
                                #     revision["slots"][slot_key]["*"]
                                if self._content_model[slot_key] == "json":
                                    self._slots[slot_key] = json.loads(
                                        self._slots[slot_key]
                                    )
                        else:  # legacy MW instances < 1.35
                            self._slots["main"] = revision["*"]
                            self._content_model["main"] = "wikitext"
                            self._slots_changed["main"] = False
                            # self._slots_sha1["main"] = revision["sha1"]
                    # todo: set content for slots not in revision["slots"] (use
                    #  SLOTS) --> create empty slots

    def try_and_renew_token(func):
        """Tries to execute the method call. If the auth token has expired already,
        the token is renewed and the method call is retried. If that also fails
        (e.g. because the session itself has expired), a full re-login is attempted.

        This decorator should be used closest to the function definition (before
        any other decorator).
        """

        def wrapper(self, *args, **kwargs):
            try:
                return func(self, *args, **kwargs)
            except mwclient.errors.APIError:
                try:
                    # First try: refresh the CSRF token
                    self.wtSite._site.get_token("csrf", force=True)
                    return func(self, *args, **kwargs)
                except mwclient.errors.APIError:
                    # Second try: full re-login (session may have expired)
                    self.wtSite._relogin()
                    return func(self, *args, **kwargs)

        return wrapper

    def parse_main_slot(self):
        """Parses the main slot content of the page
        Requires wikitext dependencies installed with 'pip install osw[wikitext]'
        """
        self._dict = wt.create_flat_content_structure_from_wikitext(
            self.get_slot_content("main"), array_mode="only_multiple"
        )

    def create_slot(self, slot_key, content_model):
        """Creates a new slot for the page. Availables Keys and content models are defined in
        SLOTS.

        Parameters
        ----------
        slot_key
            The key of the slot (e.g. 'header', 'footer', 'jsondata', etc.)
        content_model
            The content model of the slot (wikitext, json, etc.)
        """
        self._slots[slot_key] = {}
        # To avoid TypeError: argument of type 'NoneType' is not iterable in
        #  set_slot_content()
        self._slots_changed[slot_key] = False
        self._content_model[slot_key] = content_model

    @deprecated("Use get_slot_content('main') instead")
    def get_content(self):
        """Get the content of the page (slot: main). Should be replaced by
        get_slot_content('main')
        Note: The content is parsed at page initialization with
        wt.create_flat_content_structure_from_wikitext()

        Returns
        -------
            _description_
        """
        return self.get_slot_content("main")

    def get_slot_content(self, slot_key, clone: bool = True):
        """Get the content of a slot

        Parameters
        ----------
        slot_key
            The key of the slot.
        clone
            Whether to return a pointer to the slot of the page or a clone (copy).

        Returns
        -------
            the content of the slot
        """
        if slot_key not in self._slots:
            return None
        if clone:
            return deepcopy(self._slots[slot_key])
        return self._slots[slot_key]

    def get_parsed_slot_content(self, slot_key: str) -> List:
        """Gets the parsed content of a slot by calling
        wt.create_flat_content_structure_from_wikitext()
        Parsed content can be set with set_parsed_slot_content().

        Parameters
        ----------
        slot_key
            the key of the slot

        Returns
        -------
            the parsed content of the slot
        """
        content = self.get_slot_content(slot_key)
        content = wt.create_flat_content_structure_from_wikitext(content)
        return content

    def get_slot_content_model(self, slot_key):
        """Get the content model of a slot

        Parameters
        ----------
        slot_key
            The key of the slot.

        Returns
        -------
            the content model of the slot
        """
        if slot_key not in self._slots:
            return None
        return self._content_model[slot_key]

    @deprecated("Use set_slot_content('main', content) instead")
    def set_content(self, content):
        """Sets the content of the page (slot: main). Should be replaced by
        set_slot_content('main', content)

        Parameters
        ----------
        content
            The new content of the page
        """
        self.set_slot_content("main", content)

    def set_slot_content(self, slot_key, content):
        """Sets the content of a slot

        Parameters
        ----------
        slot_key
            The key of the slot
        content
            the new content of the slot

        Raises
        ------
        ValueError
            if the slot_key is not defined in SLOTS
        """
        if slot_key not in self._slots:
            slot_dict = SLOTS.get(slot_key)
            if slot_dict is None:
                raise ValueError(
                    f"Error: Slot '{slot_key}' not defined in 'SLOTS'."
                    f"Available slots: {list(SLOTS.keys())}"
                )
            content_model = slot_dict["content_model"]
            self.create_slot(slot_key, content_model)
        if self._content_model[slot_key] == "json":
            new_content_str = json.dumps(content, ensure_ascii=False)
            original_content_str = json.dumps(self._slots[slot_key], ensure_ascii=False)
            if new_content_str != original_content_str:
                self._slots_changed[slot_key] = True
        else:
            if content != self._slots[slot_key]:
                self._slots_changed[slot_key] = True
        self._slots[slot_key] = content

    def set_parsed_slot_content(self, slot_key: str, content: List):
        """Sets the parsed content of a slot by calling
        wt.get_wikitext_from_flat_content_structure().
        Parsed content can be retrieved with get_parsed_slot_content()
        or wt.create_flat_content_structure_from_wikitext().

        Parameters
        ----------
        slot_key
            the key of the slot
        content
            the new parsed content of the slot
        """
        content = wt.get_wikitext_from_flat_content_structure(content)
        self.set_slot_content(slot_key, content)

    def get_url(self) -> str:
        """Get the URL of the page

        Returns
        -------
            the URL of the page
        """
        return "https://" + self.wtSite.mw_site.host + "/wiki/" + self.title

    def is_file_page(self) -> bool:
        """Checks if this page is a file page (containing an image, pdf, etc.)

        Returns
        -------
            true if this page is a file page, else false
        """
        return self.title.startswith("File:")

    @deprecated("No longer supported")
    def append_template(self, template_name: str = None, template_params: dict = None):
        """Appends a wiki template to the parsed main slot content.
        Please note that the main slots is parsed at page initialization
        with wt.create_flat_content_structure_from_wikitext().
        Remember to call update_content() afterwards

        Parameters
        ----------
        template_name
            the name of the template, by default None
        template_params
            the parameters of the template, by default None

        Returns
        -------
            the WtPage object
        """
        self._dict.append({template_name: template_params})
        return self

    @deprecated("No longer supported")
    def append_text(self, text):
        """Appends text to the parsed main slot content.
        Please note that the main slots is parsed at page initialization
        with wt.create_flat_content_structure_from_wikitext().
        Remember to call update_content() afterwards

        Parameters
        ----------
        text:
            the text to append

        Returns
        -------
            the WtPage object
        """
        self._dict.append(text)
        return self

    @deprecated("No longer supported")
    def get_value(self, jsonpath):
        """Resolves a JSONPath expression in the parsed main slot content.
        Please note that the main slots is parsed at page initialization
        with wt.create_flat_content_structure_from_wikitext().

        Parameters
        ----------
        jsonpath
            The JSONPath expression

        Returns
        -------
            The query result
        """
        jsonpath_expr = parse(jsonpath)
        res = []
        d = dict(
            zip(range(len(self._dict)), self._dict)
        )  # convert list to dict with index
        for match in jsonpath_expr.find(d):
            res.append(match.value)
        return res

    @staticmethod
    @deprecated("No longer supported")
    def update_dict(combined: dict, update: dict) -> None:
        """Merges update into combined in place, recursing into nested dicts

        Parameters
        ----------
        combined
            The dict to merge into. Modified in place.
        update
            The dict to take the new keys and values from.
        """
        _combine_into(update, combined)

    @deprecated("No longer supported for replace=False")
    def set_value(self, jsonpath_match, value, replace=False):
        """Sets the value of a JSONPath expression in the parsed main slot content.
        Please note that the main slots is parsed at page initialization
        with wt.create_flat_content_structure_from_wikitext().
        Remember to call update_content() afterwards

        Parameters
        ----------
        jsonpath_match
            The JSONPath expression
        value
            The value to set
        replace
            Whether to replace the value, by default False

        Returns
        -------
            The WtPage object
        """
        jsonpath_expr = parse(jsonpath_match)
        d = dict(
            zip(range(len(self._dict)), self._dict)
        )  # convert list to dict with index
        # if create: jsonpath_expr.update_or_create(d, value)
        # else: jsonpath_expr.update(d, value)
        matches = jsonpath_expr.find(d)
        for match in matches:
            # str(match.full_path) raises TypeError because the keys of d are the
            # list indices, so this cannot be printed or logged as it stands
            # pprint(value)
            if not replace:
                _combine_into(value, match.value)
                value = match.value
            # pprint(value)
            match.full_path.update_or_create(d, value)
        self._dict = list(d.values())  # convert dict with index to list
        return self

    @deprecated("Use set_parsed_slot_content('main', content) instead")
    def update_content(self):
        """Updates the content of the page with the parsed content of the main slots
        by calling wt.get_wikitext_from_flat_content_structure().

        Returns
        -------
            the WtPage object
        """
        self.set_slot_content(
            "main", wt.get_wikitext_from_flat_content_structure(self._dict)
        )
        return self

    def edit(self, comment: str = None, mode="action-multislot", bot_edit: bool = True):
        """Creates / updates the content of all page slots in the wiki site

        Parameters
        ----------
        comment:
            (optional) edit comment for the page history, by default None
        mode:
            (optional) single API call ('action-multislot') or multiple (
            'action-singleslot'), by default 'action-multislot' (faster)

        Raises
        ------
        SlotsIgnoredError
            if the wiki saved the edit but ignored slots it has no role for. The
            edit is not retried.
        RuntimeError
            if the edit still fails after ``max_retry`` attempts. The last
            underlying exception is chained via ``__cause__``. Previously this
            method returned None on exhaustion, silently discarding the failure.
        """
        max_retry = 5
        last_exc: Optional[Exception] = None
        for attempt in range(max_retry):
            try:
                return self._edit(comment, mode, bot_edit)
            except SlotsIgnoredError:
                # The edit was saved; a retry would give the same result.
                raise
            except Exception as e:
                last_exc = e
                _logger.warning(
                    f"Page edit failed: {e}. Retry ({attempt + 1}/{max_retry})"
                )
                if attempt + 1 < max_retry:
                    # Attempt to recover the shared session before retrying.
                    # Guard the whole block: a recovery failure must never mask
                    # the original edit error we intend to re-raise below.
                    try:
                        # Serialize session mutations so a peer thread's request
                        # cannot read a half-cleared cookie jar / token set.
                        with self.wtSite._get_session_lock():
                            try:
                                # refresh token for longer running processes
                                self.wtSite._site.get_token("csrf", force=True)
                            except Exception:
                                # token refresh failed, attempt full re-login
                                self.wtSite._relogin()
                    except Exception:
                        pass  # recovery failed, will retry / re-raise anyway
                    sleep(5)
        raise RuntimeError(
            f"Page edit for '{self.title}' failed after {max_retry} attempts"
        ) from last_exc

    def _edit(
        self, comment: str = None, mode="action-multislot", bot_edit: bool = True
    ):
        if not comment:
            comment = "[bot] update of page content"
        if mode == "action-multislot":
            params = {}
            changed_keys = [k for k in self._slots if self._slots_changed[k]]
            for slot_key in changed_keys:
                content = self._slots[slot_key]
                if self._content_model[slot_key] == "json":
                    if not isinstance(content, str):
                        content = json.dumps(content, ensure_ascii=False)
                params["slot_" + slot_key] = content
            if changed_keys:
                self.changed = True
                response = self.wtSite.mw_site.api(
                    "editslots",
                    token=self.wtSite.mw_site.get_token("csrf"),
                    title=self.title,
                    summary=comment,
                    bot=bot_edit,
                    **params,
                )
                # Only after the call succeeded: when it raises, the retry in
                #  edit() must send the slots again.
                for slot_key in changed_keys:
                    self._slots_changed[slot_key] = False
                self.wtSite._clear_cookies()
                ignored = _ignored_slots(response)
                if ignored:
                    written = [k for k in changed_keys if k not in ignored]
                    raise SlotsIgnoredError(self.title, ignored, written)

        else:
            changed = False
            for slot_key in self._slots:
                if self._slots_changed[slot_key]:
                    changed = True
                    content = self._slots[slot_key]
                    if self._content_model[slot_key] == "json":
                        content = json.dumps(content, ensure_ascii=False)
                    self.wtSite.mw_site.api(
                        "editslot",
                        token=self.wtSite.mw_site.get_token("csrf"),
                        title=self.title,
                        slot=slot_key,
                        text=content,
                        summary=comment,
                        bot=bot_edit,
                    )
                    self._slots_changed[slot_key] = False
            if changed:
                self.changed = True

    @try_and_renew_token
    def delete(self, comment: str = None):
        """Deletes the page from the site

        Parameters
        ----------
        comment
            The delete comment, by default None
        """
        self._page.delete(comment)

    @try_and_renew_token
    def move(self, new_title: str, comment: str = None, redirect: bool = True):
        """Moves (=renames) the page to a new title

        Parameters
        ----------
        new_title
            the new title of the page
        comment
            the edit comment
        redirect
            whether to create a redirect from the old title to the new title
        """
        if new_title != self.title:
            _logger.info(f"move '{self.title}' to '{new_title}'")
            self._page.move(
                new_title=new_title, reason=comment, no_redirect=not redirect
            )
            self.title = new_title

    def get_last_changed_time(self):
        """Gets the timestamp of the last change of the page

        Returns
        -------
            a datetime string in ISO format
        """
        return datetime.fromisoformat(
            self._current_revision["timestamp"].replace("Z", "+00:00")
        )

    def diff_slots(
        self,
        slot_contents: Dict[str, Any],
        slots: Optional[Any] = None,
        normalize: Optional[Callable[[str, Any], Any]] = None,
    ) -> List[str]:
        """Names of the slots whose content on this page differs from the given one

        Parameters
        ----------
        slot_contents
            The new content of the slots by slot name.
        slots
            The slot names to compare, by default the keys of slot_contents. A slot
            that is missing on this page or in slot_contents counts as None.
        normalize
            (optional) function (slot name, content) -> content, applied to both
            sides before they are compared.

        Returns
        -------
            The names of the slots that differ, in the order of ``slots``
        """
        differing = []
        for slot in slot_contents if slots is None else slots:
            current = self.get_slot_content(slot)
            new = slot_contents.get(slot)
            if normalize is not None:
                current, new = normalize(slot, current), normalize(slot, new)
            if current != new:
                differing.append(slot)
        return differing

    def write_slots(
        self,
        slot_contents: Dict[str, Any],
        comment: Optional[str] = None,
        content_models: Optional[Dict[str, str]] = None,
        recreate: bool = False,
    ):
        """Set the content of the given slots and save them with one edit

        Parameters
        ----------
        slot_contents
            The new content of the slots by slot name.
        comment
            (optional) edit comment for the page history
        content_models
            (optional) content model by slot name for slots that are created. The
            content model defined in SLOTS is used for the others.
        recreate
            If true, every slot is created anew first (which empties it). If
            false, only slots that are missing on the page are created.
        """
        for slot, content in slot_contents.items():
            if recreate or slot not in self._slots:
                content_model = (content_models or {}).get(slot) or SLOTS[slot][
                    "content_model"
                ]
                self.create_slot(slot, content_model)
            self.set_slot_content(slot, content)
        return self.edit(comment=comment)

    def to_package_page(
        self,
        unknown_namespace_in_main: bool = False,
        include_label: bool = True,
    ) -> package.PagePackagePage:
        """This page as a PagePackagePage with the slot contents inline

        Slots without content are left out. Name and namespace are derived from the
        title, see split_page_title.

        Parameters
        ----------
        unknown_namespace_in_main
            see split_page_title
        include_label
            Whether to set the label from the "name" in jsondata
        """
        name, _, namespace_const = split_page_title(
            self.title, unknown_namespace_in_main
        )
        slots = {}
        for slot in self._slots:
            content = self.get_slot_content(slot)
            if content is None:
                continue
            slots[slot] = package.PagePackagePageSlot(
                content=content, content_model=self.get_slot_content_model(slot)
            )
        package_page = package.PagePackagePage(
            name=name, namespace=namespace_const, slots=slots
        )
        if include_label:
            label = jsondata_label(
                self.get_slot_content("jsondata"), str_only=unknown_namespace_in_main
            )
            if label is not None:
                package_page.label = label
        return package_page

    class CopyPageConfig(OswBaseModel):
        """Configuration to copy a page"""

        source_site: WtSite
        """The source site to copy the page from"""
        existing_page: str
        """The full page title of the page on the source site"""
        overwrite: Optional[bool] = False
        """If true, the page will be overwritten if it already exists on the target
        site"""
        comment: Optional[str] = None
        """Edit comment for the page history"""

        class Config:
            arbitrary_types_allowed = True

    class PageCopyResult(OswBaseModel):
        """Result of copying a page"""

        page: "WtPage"
        """The copied page"""
        target_altered: bool
        """True if the page at the target site was altered"""

        class Config:
            arbitrary_types_allowed = True

    @try_and_renew_token
    def copy(self, config: CopyPageConfig) -> PageCopyResult:
        if config.comment is None:
            config.comment = f"[bot edit] Copied from {config.source_site.mw_site.host}"
        result = config.source_site.get_page_content([config.existing_page])
        for title, slot_contents in result.contents.items():
            self.title = title
            verb = "created"
            if self.exists:
                verb = "updated"
                if config.overwrite is False:
                    return WtPage.PageCopyResult(page=self, target_altered=False)
                changed_slots = self.diff_slots(slot_contents, slots=SLOTS)
                if len(changed_slots) == 0:
                    _logger.info(
                        f"Page '{self.title}' already has the same content. It will "
                        f"not be updated."
                    )
                    return WtPage.PageCopyResult(page=self, target_altered=False)
                else:
                    _logger.info(
                        f"Page '{self.title}' has different content in slots "
                        f"{changed_slots}."
                    )
            self.write_slots(slot_contents, config.comment, recreate=True)
            s2p = (
                f"Page {verb}: 'https://{self.wtSite.mw_site.host}/wiki/{self.title}'."
            )
            if verb == "updated":
                s2p = (
                    f"Page {verb}: "
                    f"'https://{self.wtSite.mw_site.host}/w/index.php?title"
                    f"={self.title}&action=history'."
                )
            _logger.info(s2p)
            return WtPage.PageCopyResult(page=self, target_altered=True)

    class PageDumpConfig(OswBaseModel):
        """Configuration to dump wiki pages to the file system"""

        target_dir: Union[str, Path]
        """Directory to dump all contents.
        Will be created automatically if not existing"""
        namespace_as_folder: Optional[bool] = True
        """Store page contents in subfolders named according to their namespaces"""
        skip_slot_suffix_for_main: Optional[bool] = False
        """If true, do not include 'main' in the generated content file.
        Useful for pages / wikis using only the main slot."""
        dump_empty_slots: Optional[bool] = False
        """If true, dump all configured slots even empty ones.
        Useful to create initial content in these slots."""
        page_name_as_filename: Optional[bool] = False
        """Use the (human readable) name of a page also for the file naming.
        Useful to identify dumped files manually. The mapping to the page title/id
        (in general a UUID) is ensured anyway through package.json meta data."""

        class Config:
            arbitrary_types_allowed = True  # necessary to allow e.g. np.array as type

    def dump(self, config: PageDumpConfig) -> package.PagePackagePage:
        """Dump this page to the file system

        Parameters
        ----------
        config
            see WtPage.PageDumpConfig

        Returns
        -------
            Metadata of the generated dump
        """
        page_name, namespace, namespace_const = split_page_title(self.title)

        name_in_json_data = (
            "jsondata" in self._slots and "name" in self._slots["jsondata"]
        )
        label = self._slots["jsondata"]["name"] if name_in_json_data else None
        if config.page_name_as_filename and name_in_json_data:
            # Use name from jsondata as filename for the dump
            dump_name = label
        else:
            # Use page name as filename for the dump
            dump_name = page_name

        contents = {}
        content_models = {}
        for slot_key in self._slots:
            contents[slot_key] = self.get_slot_content(slot_key)
            content_models[slot_key] = self.get_slot_content_model(slot_key)

        # If the slots are empty, we still want files to fill after dumping them
        if config.dump_empty_slots:
            for slot_key in [slot for slot in SLOTS.keys() if slot not in self._slots]:
                contents[slot_key] = SLOTS[slot_key]["content_template"]
                content_models[slot_key] = SLOTS[slot_key]["content_model"]

        package_page, slot_paths, file_path = new_package_page(
            name=page_name,
            namespace_const=namespace_const,
            slot_models=content_models,
            folder=namespace if config.namespace_as_folder else None,
            file_stem=str(dump_name),
            skip_slot_suffix_for_main=config.skip_slot_suffix_for_main,
            label=label,
            has_file=self.is_file_page(),
        )

        def save_to_file(file_path__, content__):
            if not os.path.exists(os.path.dirname(file_path__)):
                os.makedirs(os.path.dirname(file_path__))
            with open(os.path.join(file_path__), "w", encoding="utf-8") as f__:
                f__.write(content__)

        for slot_key, slot_path in slot_paths.items():
            # handle subpages: the path parts are separated by "/"
            save_to_file(
                os.path.join(config.target_dir, *slot_path.split("/")),
                slot_file_text(contents[slot_key]),
            )

        if file_path is not None:
            _logger.info("download " + self.title)
            # Not mwclient's Image.download(): its direct file URL answers with
            # an HTML error page for a login that is valid for the API only
            stream = self.wtSite.download_file(self.title)
            try:
                with open(
                    os.path.join(config.target_dir, *file_path.split("/")), "wb"
                ) as fd:
                    shutil.copyfileobj(stream, fd)
            finally:
                stream.close()

        return package_page

    @try_and_renew_token
    def get_file_info_and_usage(
        self, debug: bool = False
    ) -> Dict[str, Union[str, List[str]]]:
        """For file page only: Get the file info and usage for this file page

        Parameters
        ----------
        debug
            Whether to log debug information, by default False

        Returns
        -------
            Dictionary with page titles as keys and nested dictionary with keys 'info'
            and 'usage'.
        """
        return wt.get_file_info_and_usage(
            site=self.wtSite.mw_site,
            title=wt.SearchParam(query=self.title, debug=debug),
        )[0]

    @try_and_renew_token
    def find_file_page_refs_in_slots(self, slots: List[str] = None) -> List[str]:
        """Find all file page references in the content of the given slots."""
        if slots is None:
            slots = list(self._slots.keys())
        file_page_refs = []
        for slot in slots:
            # get slot content
            content = self.get_slot_content(slot)
            if content is None:
                continue
            # find all file page references
            pattern = REGEX_PATTERN_LIB["File page strings from any text"]
            full_page_names = pattern.findall_by_group_key(
                str(content),  # make sure its a string not a dictionary
                "Full page name",
            )
            file_page_refs.extend(full_page_names)
            # Find all files in editor templates
            pattern = REGEX_PATTERN_LIB["File uuid in template"]
            res = pattern.finditer(str(content))
            # Iterate over all matches
            for match in res:
                ft = None
                # Check if the match has the groups "Editor" and "UUID" and UUID is a
                #  valid OSW ID
                try:
                    if "Editor" in match.groups and "UUID" in match.groups:
                        # construct a file page title
                        osw_id = get_osw_id(match.groups["UUID"])
                        if match.groups["Editor"] == "DrawIO":
                            ft = "File:" + osw_id + ".drawio.svg"
                        elif match.groups["Editor"] == "SvgEdit":
                            ft = "File:" + osw_id + ".svg"
                        elif match.groups["Editor"] == "Kekule":
                            ft = "File:" + osw_id + ".kekule.json"
                        elif match.groups["Editor"] == "Spreadsheet":
                            ft = "File:" + osw_id + ".luckysheet.json"
                        elif match.groups["Editor"] == "Wellplate":
                            ft = "File:" + osw_id + ".wellplate.svg"
                    if ft is not None:
                        file_page_refs.append(ft)
                except ValueError:
                    _logger.warning("Error while parsing uuid in editor template")
        return list(set(file_page_refs))

    @try_and_renew_token
    def purge(self):
        """Purge the page from the site cache.
        Triggers a rebuild / refresh of the page.
        This is useful if the page content is changed and the changes are not visible
        """
        self._page.purge()

    class ExportConfig(OswBaseModel):
        """Configuration to export a page to XML"""

        full_history: Optional[bool] = True
        """if true, export the full history of the page, else only the current revision"""
        include_templates: Optional[bool] = False
        """if true, export the templates used in the page"""

    class ExportResult(OswBaseModel):
        """Return type of export_xml"""

        xml: str
        """the XML string"""
        success: bool
        """if true, the export was successful, else false"""

    @try_and_renew_token
    def export_xml(self, config: Optional[ExportConfig] = None) -> ExportResult:
        """Exports the page to XML

        Parameters
        ----------
        config
            see ExportConfig

        Returns
        -------
            ExportResult
        """
        if config is None:
            config = WtPage.ExportConfig()
        url = (
            self.wtSite.mw_site.scheme
            + "://"
            + self.wtSite.mw_site.host
            + self.wtSite.mw_site.path
            + "index.php?title=Special:Export/"
            + self.title
        )
        data = {
            "title": "Special:Export",
            "catname": "",
            "pages": self.title,
            "wpEditToken": self.wtSite.mw_site.get_token("csrf"),
            "wpDownload": "1",
        }
        if not config.full_history:
            data["curonly"] = "1"
        if config.include_templates:
            data["templates"] = "1"
        response = self.wtSite.mw_site.connection.post(url, data=data)
        if response.status_code != 200:
            return WtPage.ExportResult(success=False, xml="")
        else:
            return WtPage.ExportResult(success=True, xml=response.text)

    class ImportConfig(OswBaseModel):
        """Configuration to import a page from XML.
        see also https://www.mediawiki.org/wiki/Manual:Importing_XML_dumps"""

        xml: str
        """the XML string to import (see WtPage.export_xml)"""
        summary: str
        """the edit summary to use for the import"""
        source_domain: str
        """the domain of the instance from which the XML was exported, e.g. mywiki.com"""
        full_history: Optional[bool] = True
        """if true, import the full history of the page, else only the current revision"""
        include_templates: Optional[bool] = False
        """if true, import the templates used in the page if contained in the XML"""
        namespace_mapping: Optional[Dict[str, str]] = {
            "Main": 0,
            "File": 6,
            "Template": 10,
            "Category": 14,
            "Item": 7000,
        }
        """mapping of namespaces names to IDs in the target instance"""
        username_mapping: Optional[Dict[str, str]] = {}
        """mapping of usernames in the XML to usernames in the target instance"""

    class ImportResult(OswBaseModel):
        """Return type of import_xml"""

        success: bool
        """if true, the import was successful, else false"""
        imported_title: str
        imported_revisions: int
        error_msg: Optional[str] = None

    @try_and_renew_token
    def import_xml(self, config: ImportConfig) -> ImportResult:
        """Imports the page from an XML export

        Parameters
        ----------
        config
            see ImportConfig

        Returns
        -------
            ExportResult
        """

        # Remove default namespace definition (see https://stackoverflow.com/questions/
        #  34009992/python-elementtree-default-namespace)
        config.xml = config.xml.replace(
            'xmlns="http://www.mediawiki.org', '_xmlns="http://www.mediawiki.org'
        )
        _logger.debug(config.xml)
        tree = et.fromstring(config.xml)  # noqa: S314 parses our own exported XML

        # Replace title and namespace with the requested ones
        tree.find(".//title").text = self.title.split(":")[1]
        tree.find(".//ns").text = str(
            config.namespace_mapping.get(self.title.split(":")[0], 0)
        )
        # Apply username mapping (user in the target system might have different names)
        for e in tree.findall(".//username"):
            e.text = config.username_mapping.get(e.text, e.text)

        config.xml = et.tostring(tree, encoding="unicode")
        # Restore default namespace definition
        config.xml = config.xml.replace(
            '_xmlns="http://www.mediawiki.org', 'xmlns="http://www.mediawiki.org'
        )

        api_url = (
            self.wtSite.mw_site.scheme
            + "://"
            + self.wtSite.mw_site.host
            + self.wtSite.mw_site.path
            + "api.php"
        )
        response = self.wtSite.mw_site.connection.post(
            url=api_url,
            data={
                "action": "import",
                "token": self.wtSite.mw_site.get_token("csrf"),
                "fullhistory": "1" if config.full_history else "0",
                "templates": "1" if config.include_templates else "0",
                "assignknownusers": "1",
                "interwikiprefix": config.source_domain,
                # "namespace": self.title.split(":")[0],
                "summary": config.summary,
                "format": "json",
            },
            files={
                "xml": (
                    "xml",
                    StringIO(config.xml),
                    "text/xml",
                )  # read config.xml as file
            },
        )

        json = response.json()
        if "error" in json:
            # print("Error: ", json)
            return WtPage.ImportResult(success=False, error_msg=json["error"]["info"])
        else:
            # print("Imported: ", json["import"][0]["title"], " with ",
            #       json["import"][0]["revisions"], " revisions")
            return WtPage.ImportResult(
                success=True,
                imported_title=json["import"][0]["title"],
                imported_revisions=json["import"][0]["revisions"],
            )


# Updating forwards refs in pydantic models
WtPage.PageCopyResult.update_forward_refs()
WtSite.CopyPagesParam.update_forward_refs()
WtSite.UploadPageParam.update_forward_refs()
WtSite.GetPageParam.update_forward_refs()
WtSite.GetPageResult.update_forward_refs()
WtSite.CreatePagePackageParam.update_forward_refs()
WtSite.UploadPagePackageParam.update_forward_refs()
WtSite.ReadPagePackageResult.update_forward_refs()
WtSite.DeletePageParam.update_forward_refs()
WtSite.JsonLdContextLoaderParams.update_forward_refs()
