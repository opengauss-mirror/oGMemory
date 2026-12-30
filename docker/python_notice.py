# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Report installed Python distributions after the image's final pip install."""

from importlib.metadata import distributions
from pathlib import Path

# Some wheels omit license files. Only supply texts for verified releases.
ROOT = Path(__file__).resolve().parents[1]
SUPPLEMENTS = {
    ("pyagfs", "1.4.0"): ("Apache-2.0", "agfs/LICENSE"),
    ("chromadb", "1.5.7"): ("Apache-2.0", "agfs/LICENSE"),
    ("insightface", "0.7.3"): ("MIT", "docker/licenses/insightface-0.7.3.txt"),
    ("cython", "3.2.5"): ("Apache-2.0", "docker/licenses/cython-3.2.5.txt"),
}


def license_files(dist, metadata):
    """Use installed RECORD paths, including legacy and PEP 639 layouts."""
    declared = metadata.get_all("License-File", [])
    for path in dist.files or ():
        name = path.name.lower().replace("-", "").replace("_", "")
        if any(path.match(item) for item in declared) or name.startswith(
            ("license", "licence", "notice", "copying", "thirdpartynotice")
        ):
            installed = dist.locate_file(path)
            if installed.is_file():
                yield installed


def main():
    print("Third-party Python distributions in this image")
    print("See each installed distribution for its full license and notices.")
    for dist in sorted(distributions(), key=lambda item: item.name.lower()):
        metadata = dist.metadata
        classifiers = [
            value for value in metadata.get_all("Classifier", [])
            if value.startswith("License ::")
        ]
        supplement = SUPPLEMENTS.get((dist.name.lower(), dist.version))
        license_name = supplement[0] if supplement else (
            metadata.get("License-Expression")
            or metadata.get("License")
            or ", ".join(classifiers)
            or "Not declared in package metadata"
        )
        print(f"\nSoftware: {dist.name} {dist.version}")
        print(f"License: {license_name}")
        print(f"Source: https://pypi.org/project/{dist.name}/{dist.version}/")
        if supplement:
            license_path = ROOT / supplement[1]
            if not license_path.is_file():
                raise FileNotFoundError(license_path)
            print(f"License file: {license_path}")
        for path in license_files(dist, metadata):
            print(f"License file: {path}")


if __name__ == "__main__":
    main()
