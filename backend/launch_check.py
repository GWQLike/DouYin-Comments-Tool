"""Read the local bundle identity before reusing a listening service."""
import json
import os
from pathlib import Path
import sys

from .build_info import BuildError, PROJECT_ROOT, read_build_info
from .service_identity import project_id
from .upstream import ENGINE_VERSION
from .version import VersionError


def expected_service(root=None, data_dir=None):
    root = Path(PROJECT_ROOT if root is None else root).resolve()
    built = read_build_info(root)
    directory = Path(data_dir or os.environ.get('DOUYIN_DATA_DIR', root / 'data')).resolve()
    return {
        'status': 'ok', 'app': 'douyin-comments', 'app_version': built.app_version,
        'build_id': built.build_id, 'engine_version': ENGINE_VERSION,
        'project_id': project_id(root, directory),
    }


def main():
    try:
        expected = expected_service()
    except (BuildError, VersionError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print('无法读取本地启动信息，请检查项目文件和数据目录设置。', file=sys.stderr)
        return 1
    print(json.dumps(expected, ensure_ascii=True, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
