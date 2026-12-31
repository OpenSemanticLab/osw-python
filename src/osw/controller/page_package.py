import importlib.util
import json
import logging
import re
import sys
from pathlib import Path
from typing import Optional, Union

from opensemantic.v1 import OswBaseModel
from pydantic.v1 import FilePath
from typing_extensions import Dict, List

import osw.model.page_package as model
from osw.auth import CredentialManager
from osw.model import page_package as package
from osw.model.page_package import NAMESPACE_CONST_TO_NAMESPACE_MAPPING
from osw.utils.regex import RegExPatternExtended
from osw.wtsite import WtPage, WtSite

_logger = logging.getLogger(__name__)

# Definition of constants
PATTERNS = {
    "Category string with prefix in quotes": RegExPatternExtended(
        description='Match: "Category:<>"',
        pattern=r".*\"(Category:.+)\"",
        group_keys=["category"],
    ),
    "Category string with prefix in context and allOf": RegExPatternExtended(
        description="Match: /wiki/Category:<>?action",
        pattern=r"./wiki\/(Category:.+)\?action",
        group_keys=["category"],
    ),
    "Category string with prefix in brackets": RegExPatternExtended(
        description="Match: [[Category:<>]] and [[HasType::Category:<>]]",
        pattern=r"\[\[.*(Category:[a-zA-z0-9]+)\]\]",
        group_keys=["category"],
    ),
    "Property sting with prefix in quotes": RegExPatternExtended(
        description='Match: "Property:<>"',
        pattern=r"\"(Property:.+)\"",
        group_keys=["property"],
    ),
    "Property string with prefix and @id": RegExPatternExtended(
        description='Match: "@id": "Property:<>"',
        pattern=r'"@id":\s*\"(Property:.+)\"',
        group_keys=["property"],
    ),
    "Listed properties": RegExPatternExtended(
        description='Match: properties: ["<>", "<>"] and '
        'ignore_properties: ["<>", "<>"]',
        pattern=r"\"*properties\":\s*\[(\"[^\].]*\")\]",
        group_keys=["property"],
    ),
    "Property strings in autocomplete queries": RegExPatternExtended(
        description="Match: [[<Property>::Category:<Category>]]",
        pattern=r"\[\[([a-zA-Z\_]+)::.*\]\]",
        group_keys=["property"],
    ),
    "Property strings in general queries": RegExPatternExtended(
        description="Match: |?<Property>= and |<Property>=",
        pattern=r"\|[\?]*\s*([^\?^\=^#^\n^\{^\}^>^<^@]+)[\s\=\|\}]+",
        group_keys=["property"],
    ),
    "Template strings": RegExPatternExtended(
        description="Match: /wiki/JsonSchema:Label=action",
        pattern=r"\"\/wiki\/(.*:.*)\?action",
        group_keys=["template"],
    ),
    "File strings": RegExPatternExtended(
        description="Match: File:OSW<uuid>.<suffix>",
        pattern=r"(File:OSW[a-f0-9]{32}\.[^\\^\/^\"^\s]+)",
        group_keys=["file"],
    ),
    "Item strings": RegExPatternExtended(
        description="Match: Item:OSW<uuid> but not subobject refs after #",
        pattern=r"(?<!#)(Item:OSW[a-f0-9]{32})",
        group_keys=["item"],
    ),
}

PATTERNS_PER_SLOT = {
    "jsondata": [
        PATTERNS["Category string with prefix in quotes"],
        PATTERNS["Property sting with prefix in quotes"],
        PATTERNS["Item strings"],
        PATTERNS["File strings"],
    ],
    "jsonschema": [
        PATTERNS["Category string with prefix in context and allOf"],
        PATTERNS["Category string with prefix in quotes"],
        PATTERNS["Property strings in autocomplete queries"],
        PATTERNS["Property strings in general queries"],
        PATTERNS["Property sting with prefix in quotes"],
        PATTERNS["Template strings"],
        PATTERNS["Item strings"],
        PATTERNS["File strings"],
    ],
}
"""
    "footer_template": [
        PATTERNS["Listed properties"],
        PATTERNS["Property strings in autocomplete queries"],
        # This may cause way to many info box labels to end up in
        # the list of requirements:
        # PATTERNS["Property strings in general queries"],

    ],
    "header_template": [
        PATTERNS["Listed properties"],
        PATTERNS["Property strings in autocomplete queries"],
        # This may cause way to many info box labels to end up in
        # the list of requirements:
        # PATTERNS["Property strings in general queries"],
    ],
    "main": [
        PATTERNS["Category string with prefix in brackets"],
    ]
}
"""

EXCEPTIONS = [
    "de",
    "en",
    "#default",
    "format",
    "machine compatible name",
    "label",
    "short name",
    "mainlabel",
    "template",
    "named args",
    "Property",
    ",",
]

EXCEPTION_PATTERNS = {
    "Contains no capital letter": RegExPatternExtended(
        description="Match e.g.: 200x800px]]|",
        pattern=r"^[^A-Z]*$",
        group_keys=[],  # no group keys
    ),
}
"""
    "Contains backward slashes": RegExPatternExtended(
        description='Match: \\',
        pattern=r'\\',
        group_keys=[],  # no group keys
    ),
    "Contains forward slashes": RegExPatternExtended(
        description='Match: /',
        pattern='\\/',
        group_keys=[],  # no group keys
    ),
    "Contains brackets": RegExPatternExtended(
        description='Match e.g.: [[Category:OSWfe72974590fd4e8ba94cd4e8366375e8]]',
        pattern=r'[\\[\\]\\(\\)\\{\\}]+',
        group_keys=[],  # no group keys
    ),
    "Contains pipe char": RegExPatternExtended(
        description='Match e.g.: |',
        pattern=r'\\|',
        group_keys=[],  # no group keys
    ),
    "Contains quotation marks": RegExPatternExtended(
        description='Match e.g.: "',
        pattern=r'\\"',
        group_keys=[],  # no group keys
    ),
    "Contains hash": RegExPatternExtended(
        description='Match e.g.: "',
        pattern=r'#',
        group_keys=[],  # no group keys
    ),
}
"""


# Definition of functions
def import_module_from_file(module_name: str, file_path: Path):
    """Imports a module from a file. THis is usefull when the module
    has "." in the name!"""
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def read_package_script_file(script_fp: Path, package_name: str = None) -> dict:
    """Reads the package info from a script file"""
    if package_name is None:
        package_name = script_fp.stem.replace(".", "_").replace("-", "_")
    package_module = import_module_from_file(package_name, script_fp)
    return {
        "package_meta_data": package_module.package_meta_data,
        "package_creation_config": package_module.package_creation_config,
        "package_creation_script_fp": script_fp,
    }


def get_listed_pages_from_package_script(package_script: dict) -> List[str]:
    """Takes in the output of read_package_script_file and returns a list of
    pages listed in the package"""
    return getattr(package_script["package_meta_data"], "page_titles", [])


def get_required_packages_from_package_script(package_script: dict) -> List[str]:
    """Takes in the output of read_package_script_file and returns a list of
    packages listed in the package"""
    return getattr(package_script["package_meta_data"], "requiredPackages", [])


def read_package_info_file(
    package_dir: Path, package_info_fn: str = "packages.json"
) -> dict:
    """Reads the package info from a file in the package directory"""
    matching_files_in_dir = list(package_dir.glob(package_info_fn))
    if len(matching_files_in_dir) == 0:
        raise FileNotFoundError(f"No file {package_info_fn} found in {package_dir}")
    if len(matching_files_in_dir) > 1:
        raise ValueError(
            f"Multiple files {package_info_fn} found in {package_dir}: {matching_files_in_dir}"
        )
    else:
        package_info_fp = matching_files_in_dir[0]
        with open(package_info_fp) as package_info_fp:
            package_info = json.load(package_info_fp)
        return package_info


def find_package_dir(
    package_or_script_name: str, search_paths: List[Path] = None
) -> Path:
    """searches for the subfolder or script name with
    name <package_or_script_name> in the search_paths"""
    if search_paths is None:
        search_paths = []
    matching_dirs = []
    for search_path in search_paths:
        matching_dirs.extend(list(search_path.glob(f"{package_or_script_name}")))
    if len(matching_dirs) == 0:
        raise FileNotFoundError(f"{package_or_script_name} not found in {search_paths}")
    if len(matching_dirs) > 1:
        raise ValueError(
            f"""Multiple elements {package_or_script_name} found in
            {search_paths}: {matching_dirs}"""
        )
    else:
        return matching_dirs[0]


def find_first_package_dir(
    package_or_script_name: str, search_paths: List[Path] = None
) -> Optional[Path]:
    """searches the search_paths in order and returns the first match

    Unlike find_package_dir, which searches all paths at once and rejects a
    name that exists in more than one of them, this prefers the earlier path.
    Returns None if no search path holds the name. A path holding more than one
    match is ambiguous on its own, so it is skipped with a warning.
    """
    if search_paths is None:
        search_paths = []
    for search_path in search_paths:
        try:
            return find_package_dir(package_or_script_name, [search_path])
        except FileNotFoundError:
            # expected: not every search path holds every package
            continue
        except ValueError as e:
            _logger.warning(
                f"Multiple elements {package_or_script_name} found in "
                f"{search_path}: {e}"
            )
    return None


def get_listed_pages_from_package_info(package_info: Union[dict, Path]) -> List[str]:
    """Takes in the output of read_package_info_file and returns a list of
    pages listed in the package"""
    if isinstance(package_info, Path):
        package_info = read_package_info_file(package_info)
    listed_pages = []
    for val in package_info["packages"].values():
        for page in val["pages"]:
            if page.get("namespace"):
                namespace = NAMESPACE_CONST_TO_NAMESPACE_MAPPING.get(page["namespace"])
            else:
                namespace = ""
            listed_pages.append(f"{namespace}:{page['name']}")
    return listed_pages


def get_required_packages_from_package_info_file(package_info: dict) -> List[str]:
    """Takes in the output of read_package_info_file and returns a list of
    packages listed in the package"""
    required_packages = []
    for val in package_info["packages"].values():
        if val.get("requiredPackages"):
            required_packages.extend(val["requiredPackages"])
    return required_packages


def check_for_exceptions(string: str) -> bool:
    """Checks if a string is listed as an exception or falls into
    an exception pattern."""
    is_exception = False
    # Check for empty string
    if len(string) == 0:
        return True
    for pattern in EXCEPTION_PATTERNS.values():
        if re.search(pattern.pattern.pattern, string):
            return True
    for exception_string in EXCEPTIONS:
        if string.lower() == exception_string:
            return True
    return is_exception


def get_required_pages_from_file(fp: Union[str, Path]) -> List[str]:
    """Returns a list of pages required by the package"""

    try:
        pre_suffix = fp.suffixes[-2]
    except IndexError:
        pre_suffix = ".slot_main"

    slot_name = pre_suffix.split(".slot_")[-1]
    with open(fp, encoding="utf-8") as f:
        content = f.read()
    return get_required_pages_from_content(slot_name, content)


def get_required_pages_from_content(
    slot: str, content: Union[str, dict, list]
) -> List[str]:
    """Returns the sorted list of pages that the content of a slot refers to.

    Parameters
    ----------
    slot
        The slot name, e.g. "jsondata" or "jsonschema". Slots without patterns
        return an empty list.
    content
        The slot content. A dict or list is serialized to JSON in the form that
        WtPage.dump writes (indent=4, ensure_ascii=False).
    """

    required_pages = []
    if not isinstance(content, str):
        content = json.dumps(content, indent=4, ensure_ascii=False)
    if not PATTERNS_PER_SLOT.get(slot):
        return required_pages
    for pattern in PATTERNS_PER_SLOT.get(slot):
        match_res = re.findall(pattern.pattern.pattern, content, re.MULTILINE)
        if match_res:
            if "category" in pattern.group_keys:
                for match in match_res:
                    required_pages.append(match)
            elif "property" in pattern.group_keys:
                for match in match_res:
                    if '"' in match:
                        results = match.split('"')
                    else:
                        results = [match]
                    for res in results:
                        intermediate = []
                        if "-" in res:
                            intermediate.append(res.split("-")[-1])
                        elif True:
                            intermediate.extend(res.split("."))
                            # intermediate.extend(res.split(":"))
                        else:
                            intermediate.append(res)
                        required_pages.extend([
                            "Property:" + s
                            for s in intermediate
                            if not s.startswith("Property:")
                            and not check_for_exceptions(s)
                            # only here to catch exceptions early
                        ])
            elif (
                "template" in pattern.group_keys
                or "item" in pattern.group_keys
                or "file" in pattern.group_keys
            ):
                for match in match_res:
                    required_pages.append(match)
    return_obj = list({
        entry for entry in required_pages if not check_for_exceptions(entry)
    })
    return_obj.sort()
    return return_obj


# Definition of classes
class PagePackageController(model.PagePackageMetaData):
    """Adds controller logic to a package definitions to create / update it"""

    class CreationConfig(OswBaseModel):
        """Configuration for creating a page package. This is the data needed to create
        a page package but is not included in the page package."""

        domain: str
        """A string formatted as domain"""
        cred_filepath: Union[str, FilePath]
        """Path to a existing credentials yaml files"""
        working_dir: Union[str, Path]
        """Working directory. Will be created automatically if not existing."""
        skip_slot_suffix_for_main: bool = False
        ignore_titles: Optional[List[str]] = None
        """List of page titles to ignore in auto-detected dependencies, e.g.,
        example files"""
        offline_pages: Optional[Dict[str, WtPage]] = None
        """A dictionary of pages that are already loaded. Pages in this dictionary
        will not be fetched again."""
        prefer_local_pages: bool = False
        """Load the pages from the local working directory
        instead of the server if set to True."""
        generate_package_documentation_page: bool = True
        """Automatically generate a documentation page for the package
        in the target instance and include it in the package."""
        generate_python_code: bool = False
        """Whether to generate python code for the data models."""
        python_code_working_dir: Optional[Union[str, Path]] = None
        """Working directory for python code generation. If set, pydantic v2 data models
        will be generated in this directory, v1 models in a /v1 subdirectory.
        """
        python_code_filename: Optional[str] = "_model_generated.py"
        """Filename for the generated python code."""

        class Config:
            arbitrary_types_allowed = True

    def create(
        self,
        creation_config: CreationConfig,
    ):
        """creates or updates the package

        Parameters
        ----------
        creation_config
            see PagePackageController.CreationConfig
        """
        # Create a WtSite instance to load pages from the specified domain
        wtsite = WtSite(
            WtSite.WtSiteConfig(
                iri=creation_config.domain,
                cred_mngr=CredentialManager(
                    cred_filepath=creation_config.cred_filepath
                ),
            )
        )

        if (
            creation_config.generate_package_documentation_page
            or creation_config.generate_python_code
        ):
            from osw.core import OSW

            osw_obj = OSW(site=wtsite)

        # Create a PagePackageBundle instance
        bundle = package.PagePackageBundle(
            publisher=self.publisher,
            author=self.author,
            language=self.language,
            publisherURL=f"https://github.com/{self.repo_org}/{self.repo}",
            packages={
                f"{self.name}": package.PagePackage(
                    globalID=f"{self.id}",
                    label=self.name,
                    version=self.version,
                    requiredExtensions=self.requiredExtensions,
                    requiredPackages=self.requiredPackages,
                    description=self.description,
                    baseURL=f"https://raw.githubusercontent.com/"
                    f"{self.repo_org}/"
                    f"{self.repo}/"
                    f"{self.branch}/"
                    f"{self.subdir}/",
                )
            },
        )

        offline_pages = creation_config.offline_pages
        local_pages = {}
        if creation_config.prefer_local_pages:
            # Read the local pages from the package
            result = wtsite.read_page_package(
                WtSite.ReadPagePackageParam(
                    package_name=self.name,
                    storage_path=Path(creation_config.working_dir),
                )
            )
            local_pages = {p.title: p for p in result.pages}
            if offline_pages is None:
                offline_pages = local_pages
            else:
                # Merge the local pages with the offline pages
                offline_pages.update(local_pages)

        if (
            creation_config.generate_python_code
            and creation_config.python_code_working_dir is not None
        ):
            python_code_path = Path(creation_config.python_code_working_dir)
            python_code_path /= creation_config.python_code_filename
            python_code_path_v1 = Path(creation_config.python_code_working_dir) / "v1"
            python_code_path_v1 /= creation_config.python_code_filename
            schema_titles = self.page_titles
            # remove duplicates and entries in ignore_titles
            schema_titles = list(
                set(schema_titles)
                - (
                    set(creation_config.ignore_titles)
                    if creation_config.ignore_titles
                    else set()
                )
            )
            # remove all schemas that do not start with "Category:"
            schema_titles = [
                title for title in schema_titles if title.startswith("Category:")
            ]

            osw_obj.fetch_schema(
                fetchSchemaParam=OSW.FetchSchemaParam(
                    schema_title=schema_titles,
                    offline_pages=offline_pages,
                    result_model_path=python_code_path,
                    mode="replace",
                    generator_options={"output_model_type": "pydantic_v2.BaseModel"},
                )
            )

            osw_obj.fetch_schema(
                fetchSchemaParam=OSW.FetchSchemaParam(
                    schema_title=schema_titles,
                    offline_pages=offline_pages,
                    result_model_path=python_code_path_v1,
                    mode="replace",
                    generator_options={"output_model_type": "pydantic.BaseModel"},
                )
            )

        if creation_config.generate_package_documentation_page:
            # update or create PagePackage site
            from opensemantic.core.v1 import Description, Label, PagePackage

            for p in bundle.packages.values():
                res = wtsite.semantic_search(
                    "[[" + PagePackage.get_cls_iri() + "]][[HasId::" + p.globalID + "]]"
                )
                pp: PagePackage = None
                if len(res) == 0:
                    # generate deterministic entity from globalID
                    import uuid as uuid_module

                    pp = PagePackage(
                        label=[Label(text=p.globalID)],
                        uuid=str(
                            uuid_module.uuid5(uuid_module.NAMESPACE_URL, p.globalID)
                        ),
                    )
                else:
                    # load entity
                    pp = PagePackage[res[0]]

                if pp.get_iri() not in self.page_titles:
                    # prepend
                    self.page_titles.insert(0, pp.get_iri())

                pp.description = [Description(text=p.description)]
                pp.global_id = p.globalID
                pp.version = p.version
                pp.url = [bundle.publisherURL]
                pp.parts = self.page_titles
                # this will prevent the meta from being updated with the change-id
                # which would lead to unnecessary updates of the documentation page
                pp.meta = None
                pp.store_jsonld()

        # Create a PagePackageConfig instance
        config = package.PagePackageConfig(
            name=self.name,
            config_path=Path(creation_config.working_dir) / "packages.json",
            content_path=Path(creation_config.working_dir) / self.subdir,
            bundle=bundle,
            titles=self.page_titles,
            ignore_titles=creation_config.ignore_titles,
            skip_slot_suffix_for_main=creation_config.skip_slot_suffix_for_main,
        )
        # Create the page package in the working directory
        wtsite.create_page_package(
            WtSite.CreatePagePackageParam(
                config=config,
                offline_pages=offline_pages,
            )
        )

    class GetRequiredPagesParams(OswBaseModel):
        creation_config: "PagePackageController.CreationConfig"
        direct_call: bool = True
        """Whether this function is called directly"""

    def get_required_pages(
        self, params: GetRequiredPagesParams
    ) -> Dict[str, Union[List[str], Dict[str, List[str]]]]:
        """Returns a list of pages required by the package"""

        required_pages_path = (
            Path(params.creation_config.working_dir) / "required_pages.json"
        )
        required_pages_dict = {}
        if required_pages_path.exists() and not params.direct_call:
            with open(required_pages_path) as f:
                self.requiredPages = json.load(f)["list"]
        else:
            self.requiredPages = []
            content_path = Path(params.creation_config.working_dir) / self.subdir
            list_of_files = list(content_path.glob("**/*"))
            # parse the files
            for title in self.page_titles:
                required_pages_dict[title] = {}
                title_specific_files = [
                    file for file in list_of_files if title.split(":")[-1] in file.name
                ]
                for file in title_specific_files:
                    # For now: skip non (!) wikitext and json files
                    if file.suffix not in [".wikitext", ".json"]:
                        continue
                    try:
                        pre_suffix = file.suffixes[-2]
                    except IndexError:
                        pre_suffix = ".slot_main"
                    slot_name = pre_suffix.split(".slot_")[-1]
                    required_pages = get_required_pages_from_file(file)
                    """File specific required pages"""
                    self.requiredPages.extend(required_pages)
                    if required_pages:
                        required_pages_dict[title][slot_name] = required_pages
                if not required_pages_dict[title]:  # test if empty
                    del required_pages_dict[title]
            # Remove duplicates
            self.requiredPages = list(set(self.requiredPages))
        self.requiredPages.sort()
        return_obj = {"list": self.requiredPages, "dict": required_pages_dict}
        with open(required_pages_path, "w", encoding="utf-8") as f:
            json.dump(return_obj, f, indent=4, ensure_ascii=False)

        return return_obj

    class CheckRequiredPagesParams(OswBaseModel):
        creation_config: "PagePackageController.CreationConfig"
        direct_call: bool = True
        """Whether this function is called directly and therefore to call
        get_required_pages() before checking for missing pages"""
        read_listed_pages_from_script: bool = False
        """Whether to read the listed pages and package info from the script
        file or from the package info file (default: packages.json)"""
        script_dir: Union[str, Path] = None
        """Path to the directory where the package creation script is stored.
        Only required if read_listed_pages_from_script is True"""
        label_missing_pages: bool = None
        """Whether to get the labels of the missing pages from the OSW"""
        additional_script_dirs: List[Union[str, Path]] = None
        """Additional directories to search for management scripts of dependencies
        Note: This may lead to errors for relative imports"""
        additional_package_dirs: List[Union[str, Path]] = None
        """Additional directories to search for dependencies"""

        # class Config:
        #     arbitrary_types_allowed = True

    def check_required_pages(
        self,
        params: CheckRequiredPagesParams,
    ):
        """Checks if all required pages are listed in the package and packages
        listed as requiredPackages. Simultaneously checks for redundant pages
        along the dependency chain.
        """
        if params.label_missing_pages is None:
            params.label_missing_pages = params.direct_call

        if params.additional_package_dirs is None:
            params.additional_package_dirs = []
        if params.additional_script_dirs is None:
            params.additional_script_dirs = []

        # Set self.requiredPages (either load from file or generate list)
        if params.direct_call:
            self.get_required_pages(
                PagePackageController.GetRequiredPagesParams(**params.dict())
            )
        # For debugging the recursive function
        rec_count = 0

        def recursive(
            package_to_process: str,
            processed_packages: List[str],
            listed_pages: Dict[str, List[str]],
            redundant_pages: Dict[str, List[str]],
        ):
            nonlocal rec_count
            rec_count += 1
            # else:
            if params.read_listed_pages_from_script:
                search_paths = [params.script_dir]
                search_paths.extend(params.additional_script_dirs)
                # Prefer the script in script_dir over the additional dirs,
                # instead of failing on a script present in several.
                script_path = find_first_package_dir(
                    f"{package_to_process}.py", search_paths
                )
                new_listed_pages = []
                required_packages = []
                if script_path is None:
                    _logger.warning(
                        f"Package script for {package_to_process} not found in any "
                        f"of the search paths: {search_paths}"
                    )
                else:
                    try:
                        package_script = read_package_script_file(script_path)
                        new_listed_pages = get_listed_pages_from_package_script(
                            package_script
                        )
                        required_packages = get_required_packages_from_package_script(
                            package_script
                        )
                    except Exception as e:
                        _logger.warning(
                            f"Error reading package script for "
                            f"{package_to_process}: {e}"
                        )
            else:
                search_paths = [params.creation_config.working_dir.parent]
                search_paths.extend(params.additional_package_dirs)
                # Prefer the package in the working dir over the additional
                # dirs, instead of failing on a package present in several.
                package_dir = find_first_package_dir(package_to_process, search_paths)
                new_listed_pages = []
                required_packages = []
                if package_dir is None:
                    _logger.warning(
                        f"Package info for {package_to_process} not found in any "
                        f"of the search paths: {search_paths}"
                    )
                else:
                    try:
                        package_info = read_package_info_file(package_dir)
                        new_listed_pages = get_listed_pages_from_package_info(
                            package_info
                        )
                        required_packages = (
                            get_required_packages_from_package_info_file(package_info)
                        )
                    except Exception as e:
                        _logger.warning(
                            f"Error reading package info for {package_to_process}: {e}"
                        )
            # Check for redundant pages
            for pack_ in listed_pages.keys():
                new_redundant_pages = list(
                    set(new_listed_pages) & set(listed_pages[pack_])
                )
                for page_ in new_redundant_pages:
                    if redundant_pages.get(page_):
                        if pack_ not in redundant_pages[page_]:
                            redundant_pages[page_].append(package_to_process)
                    else:
                        redundant_pages[page_] = [pack_, package_to_process]
            # Add new listed pages to listed_pages
            listed_pages[package_to_process] = new_listed_pages
            # Document that this package has been processed
            processed_packages.append(package_to_process)
            # Prepare the return value
            return_val = {
                "processed_packages": processed_packages,
                "listed_pages": listed_pages,
                "redundant_pages": redundant_pages,
            }
            # Recursion Base case
            if len(required_packages) == 0:
                return return_val
            else:  # Recursion
                for pack_ in required_packages:
                    # Don't process packages that have already been processed
                    if pack_ in processed_packages:
                        continue
                    ret = recursive(
                        package_to_process=pack_,
                        processed_packages=processed_packages,
                        listed_pages=listed_pages,
                        redundant_pages=redundant_pages,
                    )
                    # Combine the returns
                    for pack__ in ret["listed_pages"].keys():
                        if return_val["listed_pages"].get(pack__):
                            return_val["listed_pages"][pack__].extend(
                                ret["listed_pages"][pack__]
                            )
                        else:
                            return_val["listed_pages"][pack__] = ret["listed_pages"][
                                pack__
                            ]
                    for pack__ in ret["processed_packages"]:
                        if pack__ not in return_val["processed_packages"]:
                            return_val["processed_packages"].append(pack__)
                    for page__ in ret["redundant_pages"].keys():
                        if return_val["redundant_pages"].get(page__):
                            for pack__ in ret["redundant_pages"][page__]:
                                if pack__ not in return_val["redundant_pages"][page__]:
                                    return_val["redundant_pages"][page__].append(pack__)
                        else:
                            return_val["redundant_pages"][page__] = ret[
                                "redundant_pages"
                            ][page__]

                return return_val

        # Call recursive function
        rec_ret = recursive(
            package_to_process=self.repo,
            processed_packages=[],
            listed_pages={},
            redundant_pages={},
        )
        # print(f"Recursive function called {rec_count} times.")
        # Report on redundantly listed pages
        for pg in rec_ret["redundant_pages"].keys():
            pks = rec_ret["redundant_pages"][pg]
            _logger.warning(f"Page {pg} is listed in {len(pks)} packages!: {pks}")
        # Get all listed pages
        all_listed_pages = []
        for pck in rec_ret["listed_pages"].keys():
            all_listed_pages.extend(rec_ret["listed_pages"][pck])
        # Check if all required pages are listed
        missing_pages = list(set(self.requiredPages) - set(all_listed_pages))
        missing_pages.sort()
        # Save the missing pages to a file
        if params.direct_call:
            with open(
                file=Path(params.creation_config.working_dir) / "missing_pages.json",
                mode="w",
                encoding="utf-8",
            ) as f:
                json.dump(missing_pages, f, indent=4, ensure_ascii=False)

        if params.label_missing_pages:
            # Reading missing page labels from file if it already exists
            missing_pages_labeled_fp = (
                Path(params.creation_config.working_dir) / "missing_pages_labeled.json"
            )
            prev_missing_page_labels = {}
            if missing_pages_labeled_fp.exists():
                with open(missing_pages_labeled_fp, encoding="utf-8") as f:
                    prev_missing_page_labels = json.load(f)
            # Create a new dict for the labels of missing pages to avoid unwanted
            # migration of "old" keys
            missing_pages_labeled = {}
            # Only query pages that are not yet labeled
            pages_to_query = list(
                set(missing_pages) - set(prev_missing_page_labels.keys())
            )  # pages that are not yet labeled

            found_pages = {}
            if len(pages_to_query) != 0:
                # Get the labels of the missing pages from the OSW
                wtsite_obj = WtSite(
                    WtSite.WtSiteConfig(
                        iri=params.creation_config.domain,
                        cred_mngr=CredentialManager(
                            cred_filepath=params.creation_config.cred_filepath
                        ),
                    )
                )
                # Query pages
                pages = wtsite_obj.get_page(
                    WtSite.GetPageParam(titles=pages_to_query)
                ).pages
                # Process returned pages
                for page in pages:
                    title = page.title
                    jsondata = page.get_slot_content("jsondata")
                    if jsondata is None:
                        label = "Page has no jsondata."
                    else:
                        label = "Page has no label."
                        if jsondata.get("label"):
                            label = jsondata["label"][0]["text"]
                    found_pages[title] = label

            # Add found pages to missing_pages_labeled_new
            for page_ in missing_pages:
                if prev_missing_page_labels.get(page_):
                    missing_pages_labeled[page_] = prev_missing_page_labels[page_]
                elif found_pages.get(page_):
                    missing_pages_labeled[page_] = found_pages[page_]
                else:
                    missing_pages_labeled[page_] = (
                        f"Page not found in {params.creation_config.domain}."
                    )
            with open(missing_pages_labeled_fp, "w", encoding="utf-8") as f:
                json.dump(missing_pages_labeled, f, indent=4, ensure_ascii=False)


PagePackageController.CheckRequiredPagesParams.update_forward_refs()
PagePackageController.GetRequiredPagesParams.update_forward_refs()
