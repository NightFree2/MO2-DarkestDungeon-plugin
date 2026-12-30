import json
import logging
import re
import shutil
from pathlib import Path
from xml.etree import ElementTree as ET

from PyQt6.QtCore import QDir, QFileInfo, QTimer

import mobase
import vdf  # pyright: ignore[reportMissingTypeStubs]

from ..basic_game import BasicGame, BasicGameSaveGame
from ..steam_utils import find_steam_path, parse_library_info

logger = logging.getLogger(__name__)

STEAM_APP_ID = "262060"


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _find_element_text(root: ET.Element, name: str) -> str:
    for element in root.iter(name):
        if isinstance(element.text, str):
            return element.text
    return ""


class ModXmlInfo:
    def __init__(
        self,
        title: str,
        version: tuple[int, int, int],
        tags: list[str],
        published_file_id: str,
    ):
        self.title = title
        self.version = version
        self.tags = tags
        self.published_file_id = published_file_id

    @classmethod
    def parse(cls, xml_file: Path) -> "ModXmlInfo":
        title = "未命名mod"
        version = (0, 0, 0)
        tags: list[str] = []
        published_file_id = ""
        try:
            root = ET.fromstring(_read_text_with_fallback(xml_file).strip())
            title_text = _find_element_text(root, "Title").strip()
            title = re.sub(r'[\\/:*?"<>|]', "_", title_text).strip(" .") or title

            def int_tag(name: str) -> int:
                text = _find_element_text(root, name).strip()
                if not text:
                    return 0
                try:
                    return int(float(text))
                except ValueError:
                    return 0

            version = (
                int_tag("VersionMajor"),
                int_tag("VersionMinor"),
                int_tag("VersionPatch") or int_tag("TargetBuild"),
            )
            tags = [
                element.text.strip()
                for element in root.iter("Tags")
                if isinstance(element.text, str) and element.text.strip()
            ]
            published_file_id = _find_element_text(root, "PublishedFileId").strip()
        except Exception:
            logger.exception(f"Failed to parse mod project file {xml_file}")
        return cls(title, version, tags, published_file_id)


def _copy_mod_folder(src: Path, dst_base: Path) -> Path:
    target = dst_base
    index = 1
    while target.exists():
        suffix = "_copy" if index == 1 else f"_copy{index}"
        target = dst_base.with_name(f"{dst_base.name}{suffix}")
        index += 1
    try:
        shutil.copytree(src, target)
    except Exception:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        raise
    return target


class DarkestDungeonModDataChecker(mobase.ModDataChecker):
    def __init__(self):
        super().__init__()
        self.validDirNames = [
            "activity_log",
            "audio",
            "campaign",
            "colours",
            "curios",
            "cursors",
            "dlc",
            "dungeons",
            "effects",
            "fe_flow",
            "fonts",
            "fx",
            "game_over",
            "heroes",
            "inventory",
            "loading_screen",
            "localization",
            "loot",
            "maps",
            "modes",
            "monsters",
            "overlays",
            "panels",
            "props",
            "raid",
            "raid_result",
            "scripts",
            "scrolls",
            "shaders",
            "shared",
            "trinkets",
            "upgrades",
            "video",
        ]

    def dataLooksValid(
        self, filetree: mobase.IFileTree
    ) -> mobase.ModDataChecker.CheckReturn:
        for entry in filetree:
            if not entry.isDir():
                continue
            if entry.name().casefold() in self.validDirNames:
                return mobase.ModDataChecker.VALID
        return mobase.ModDataChecker.INVALID


class DarkestDungeonSaveGame(BasicGameSaveGame):
    def __init__(self, filepath: Path):
        super().__init__(filepath)
        dataPath = filepath.joinpath("persist.game.json")
        self.name: str = ""
        if self.isBinary(dataPath):
            self.loadBinarySaveFile(dataPath)
        else:
            self.loadJSONSaveFile(dataPath)

    @staticmethod
    def isBinary(dataPath: Path) -> bool:
        with dataPath.open(mode="rb") as fp:
            magic = fp.read(4)
            # magic number in binary save files
            return magic == b"\x01\xb1\x00\x00"

    def loadJSONSaveFile(self, dataPath: Path):
        text = dataPath.read_text()
        content = json.loads(text)
        data = content["data"]
        self.name = str(data["estatename"])

    def loadBinarySaveFile(self, dataPath: Path):
        # see https://github.com/robojumper/DarkestDungeonSaveEditor
        with dataPath.open(mode="rb") as fp:
            # read Header

            # skip to headerLength
            fp.seek(8, 0)
            headerLength = int.from_bytes(fp.read(4), "little")
            if headerLength != 64:
                raise ValueError("Header Length is not 64: " + str(headerLength))
            fp.seek(4, 1)

            # meta1Size = int.from_bytes(fp.read(4), "little")
            fp.seek(4, 1)
            # numMeta1Entries = int.from_bytes(fp.read(4), "little")
            fp.seek(4, 1)

            meta1Offset = int.from_bytes(fp.read(4), "little")
            fp.seek(16, 1)
            numMeta2Entries = int.from_bytes(fp.read(4), "little")
            meta2Offset = int.from_bytes(fp.read(4), "little")
            fp.seek(4, 1)

            # dataLength = int.from_bytes(fp.read(4), "little")
            fp.seek(4, 1)

            dataOffset = int.from_bytes(fp.read(4), "little")

            # read Meta1 Block
            fp.seek(meta1Offset, 0)
            meta1DataLength = meta2Offset - meta1Offset
            if meta1DataLength % 16 != 0:
                raise ValueError(
                    "Meta1 has wrong number of bytes: " + str(meta1DataLength)
                )

            # read Meta2 Block
            fp.seek(meta2Offset, 0)
            meta2DataLength = dataOffset - meta2Offset
            if meta2DataLength % 12 != 0:
                raise ValueError(
                    "Meta2 has wrong number of bytes: " + str(meta2DataLength)
                )
            meta2List: list[tuple[int, int, int]] = []
            for _ in range(numMeta2Entries):
                entryHash = int.from_bytes(fp.read(4), "little")
                offset = int.from_bytes(fp.read(4), "little")
                fieldInfo = int.from_bytes(fp.read(4), "little")
                meta2List.append((entryHash, offset, fieldInfo))

            # read Data
            fp.seek(dataOffset, 0)
            for x in range(numMeta2Entries):
                meta2Entry = meta2List[x]
                fp.seek(dataOffset + meta2Entry[1], 0)
                nameLength = (meta2Entry[2] & 0b11111111100) >> 2
                # null terminated string
                nameBytes = fp.read(nameLength - 1)
                fp.seek(1, 1)
                name = bytes.decode(nameBytes, "utf-8")
                if name != "estatename":
                    continue
                valueLength = int.from_bytes(fp.read(4), "little")
                valueBytes = fp.read(valueLength - 1)
                value = bytes.decode(valueBytes, "utf-8")
                self.name = value
                break

    def getName(self) -> str:
        if self.name == "":
            return super().getName()
        return self.name


class DarkestDungeonGame(BasicGame):
    Name = "DarkestDungeon"
    Author = "erri120"
    Version = "0.3.0"

    GameName = "Darkest Dungeon"
    GameShortName = "darkestdungeon"
    GameNexusName = "darkestdungeon"
    GameNexusId = 804
    GameSteamId = 262060
    GameGogId = 1450711444
    GameBinary = "_windows/win64/Darkest.exe"
    GameDataPath = "mods//MOD"
    GameDocumentsDirectory = "%DOCUMENTS%/Darkest"
    GameSavesDirectory = "%GAME_DOCUMENTS%"
    GameSupportURL = "https://github.com/ModOrganizer2/modorganizer-basic_games/wiki/Game:-Darkest-Dungeon"

    def init(self, organizer: mobase.IOrganizer) -> bool:
        super().init(organizer)
        self._organizer = organizer
        self._register_feature(DarkestDungeonModDataChecker())
        if not organizer.pluginList().onRefreshed(self._onPluginRefreshed):
            logger.warning("Failed to register plugin list refresh callback")
        return True

    def _get_workshop_paths(self) -> list[Path]:
        """Return all Steam workshop directories containing Darkest Dungeon data."""
        steam_path = find_steam_path()
        if steam_path is None:
            return []

        library_paths: list[Path] = []
        try:
            library_folders = parse_library_info(
                steam_path / "steamapps" / "libraryfolders.vdf"
            )
            library_paths.extend(folder.path for folder in library_folders)
        except Exception:
            logger.exception("Failed to read Steam library folders")
        library_paths.append(steam_path)

        workshop_paths: list[Path] = []
        for library_path in library_paths:
            workshop_path = library_path / "steamapps" / "workshop"
            acf_path = workshop_path / f"appworkshop_{STEAM_APP_ID}.acf"
            if acf_path.is_file() and workshop_path not in workshop_paths:
                workshop_paths.append(workshop_path)
        return workshop_paths

    @staticmethod
    def _read_workshop_items(acf_path: Path) -> dict[str, dict[str, str]]:
        try:
            with acf_path.open("r", encoding="utf-8", errors="ignore") as fp:
                data = vdf.load(fp)
        except Exception:
            logger.exception(f"Failed to parse workshop file {acf_path}")
            return {}
        app_workshop = data.get("AppWorkshop", {})
        items = app_workshop.get("WorkshopItemDetails", {}) if isinstance(app_workshop, dict) else {}
        if not isinstance(items, dict):
            return {}
        return {
            str(published_id): item
            for published_id, item in items.items()
            if isinstance(item, dict)
        }

    @staticmethod
    def _find_imported_workshop_mods(mods_path: Path) -> dict[str, Path]:
        imported: dict[str, Path] = {}
        for manifest in mods_path.glob("*/project_file/w*.manifest"):
            published_id = manifest.stem[1:]
            if published_id:
                imported[published_id] = manifest.parent.parent
        return imported

    @staticmethod
    def _organize_copied_workshop_mod(
        mod_folder: Path, published_id: str, manifest_text: str
    ) -> None:
        project_dir = mod_folder / "project_file"
        preview_dir = mod_folder / "preview_file"
        project_dir.mkdir(exist_ok=True)
        preview_dir.mkdir(exist_ok=True)

        for name in ("modfiles.txt", "steam_workshop_uploader.log"):
            file_path = mod_folder / name
            if file_path.exists():
                file_path.unlink()

        preview_file = mod_folder / "preview_icon.png"
        if preview_file.is_file():
            preview_file.replace(preview_dir / f"{published_id}.png")

        xml_file = mod_folder / "project.xml"
        if xml_file.is_file():
            xml_file.replace(project_dir / f"{published_id}.xml")

        (project_dir / f"w{published_id}.manifest").write_text(
            manifest_text, encoding="utf-8"
        )

    def _update_mod_metadata(self, mods_path: Path) -> None:
        mod_list = self._organizer.modList()
        for mod_name in mod_list.allMods():
            mod = mod_list.getMod(mod_name)
            if mod is None:
                continue
            mod_folder = mods_path / mod_name
            if not mod_folder.is_dir():
                continue

            project_files = sorted((mod_folder / "project_file").glob("*.xml"))
            xml_file = project_files[0] if project_files else mod_folder / "project.xml"
            if not xml_file.is_file():
                continue

            manifest_files = sorted((mod_folder / "project_file").glob("*.manifest"))
            manifest_file = manifest_files[0] if manifest_files else None
            info = ModXmlInfo.parse(xml_file)

            if not mod.version().isValid() and any(info.version):
                mod.setVersion(mobase.VersionInfo(*info.version))

            categories = mod.categories()
            for tag in info.tags:
                if tag not in categories:
                    mod.addCategory(tag)
                    categories.append(tag)

            if manifest_file is not None and manifest_file.name.startswith("w"):
                if "workshop mod" not in categories:
                    mod.addCategory("workshop mod")
                if not mod.url():
                    published_id = (
                        info.published_file_id or manifest_file.stem[1:]
                    )
                    mod.setUrl(
                        "https://steamcommunity.com/sharedfiles/filedetails/"
                        f"?id={published_id}"
                    )
            elif manifest_file is not None and manifest_file.name.startswith("l"):
                if "local mod" not in categories:
                    mod.addCategory("local mod")

    def _import_workshop_mods(self, mods_path: Path) -> int:
        imported_count = 0
        imported = self._find_imported_workshop_mods(mods_path)
        for workshop_path in self._get_workshop_paths():
            acf_path = workshop_path / f"appworkshop_{STEAM_APP_ID}.acf"
            workshop_items = self._read_workshop_items(acf_path)
            content_dir = workshop_path / "content" / STEAM_APP_ID

            for published_id, item in workshop_items.items():
                if published_id in imported:
                    continue
                src = content_dir / published_id
                project_xml = src / "project.xml"
                if not project_xml.is_file():
                    logger.debug(
                        f"Workshop mod {published_id} not found in {content_dir}"
                    )
                    continue

                info = ModXmlInfo.parse(project_xml)
                manifest_text = str(item.get("manifest", ""))
                target: Path | None = None
                try:
                    target = _copy_mod_folder(src, mods_path / info.title)
                    self._organize_copied_workshop_mod(
                        target, published_id, manifest_text
                    )
                except Exception:
                    if target is not None:
                        shutil.rmtree(target, ignore_errors=True)
                    logger.exception(
                        f"Failed to import workshop mod {published_id} from {src}"
                    )
                    continue

                imported[published_id] = target
                imported_count += 1
                logger.info(
                    f"Imported workshop mod '{info.title}' ({published_id}) to {target}"
                )
        return imported_count

    def _check_workshop_updates(self, mods_path: Path) -> None:
        imported = self._find_imported_workshop_mods(mods_path)
        for workshop_path in self._get_workshop_paths():
            acf_path = workshop_path / f"appworkshop_{STEAM_APP_ID}.acf"
            workshop_items = self._read_workshop_items(acf_path)
            content_dir = workshop_path / "content" / STEAM_APP_ID

            for published_id, item in workshop_items.items():
                mod_folder = imported.get(published_id)
                if mod_folder is None:
                    continue
                new_manifest = str(item.get("manifest", ""))
                manifest_file = (
                    mod_folder / "project_file" / f"w{published_id}.manifest"
                )
                old_manifest = (
                    manifest_file.read_text(encoding="utf-8", errors="ignore")
                    if manifest_file.is_file()
                    else ""
                )
                if new_manifest == old_manifest:
                    continue

                project_xml = content_dir / published_id / "project.xml"
                if not project_xml.is_file():
                    continue
                info = ModXmlInfo.parse(project_xml)
                mod = self._organizer.modList().getMod(mod_folder.name)
                if mod is not None and any(info.version):
                    mod.setNewestVersion(mobase.VersionInfo(*info.version))
                manifest_file.write_text(new_manifest, encoding="utf-8")
                logger.info(
                    f"Workshop mod {published_id} has a newer manifest"
                )

    def _onPluginRefreshed(self) -> None:
        imported_count = 0
        try:
            mods_path = Path(self._organizer.modsPath())
            mods_path.mkdir(parents=True, exist_ok=True)
            self._update_mod_metadata(mods_path)
            imported_count = self._import_workshop_mods(mods_path)
            self._check_workshop_updates(mods_path)
        except Exception:
            logger.exception(
                "Failed while processing Darkest Dungeon workshop mods"
            )

        if imported_count > 0:
            logger.info(
                f"Imported {imported_count} new workshop mod(s), "
                "refreshing MO2 mod list"
            )
            QTimer.singleShot(0, self._refresh_organizer)

    def _refresh_organizer(self) -> None:
        try:
            self._organizer.refresh()
        except Exception:
            logger.exception("Failed to refresh MO2 mod list")

    def executables(self) -> list[mobase.ExecutableInfo]:
        game_name = self.gameName()
        game_dir = self.gameDirectory()

        return [
            mobase.ExecutableInfo(
                f"{game_name} Steam x64",
                QFileInfo(game_dir, "_windows/win64/Darkest.exe"),
            ).withWorkingDirectory(game_dir),
            mobase.ExecutableInfo(
                f"{game_name} x64",
                QFileInfo(game_dir, "_windowsnosteam/win64/Darkest.exe"),
            ).withWorkingDirectory(game_dir),
            mobase.ExecutableInfo(
                f"{game_name} Steam x32",
                QFileInfo(game_dir, "_windows/win32/Darkest.exe"),
            ).withWorkingDirectory(game_dir),
            mobase.ExecutableInfo(
                f"{game_name} x32",
                QFileInfo(game_dir, "_windowsnosteam/win32/Darkest.exe"),
            ).withWorkingDirectory(game_dir),
        ]

    @staticmethod
    def getCloudSaveDirectory() -> str | None:
        steamPath = find_steam_path()
        if steamPath is None:
            return None

        userData = steamPath.joinpath("userdata")
        for child in userData.iterdir():
            name = child.name
            try:
                userID = int(name)
            except ValueError:
                userID = -1
            if userID == -1:
                continue
            cloudSaves = child.joinpath("262060", "remote")
            if cloudSaves.exists() and cloudSaves.is_dir():
                return str(cloudSaves)
        return None

    def savesDirectory(self) -> QDir:
        documentsSaves = self.documentsDirectory()

        if not self.is_steam():
            return documentsSaves

        cloudSaves = self.getCloudSaveDirectory()
        if cloudSaves is None:
            return documentsSaves

        return QDir(cloudSaves)

    def listSaves(self, folder: QDir) -> list[mobase.ISaveGame]:
        profiles: list[Path] = []
        for path in Path(folder.absolutePath()).glob("profile_*"):
            # profile_9 is only for the Multiplayer DLC "The Butcher's Circus"
            # and contains different files than other profiles
            if path.name == "profile_9":
                continue
            profiles.append(path)

        return [DarkestDungeonSaveGame(path) for path in profiles]
