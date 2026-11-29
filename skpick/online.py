import copy
import json
import os.path
import time

import pandas as pd
import requests
from ditk import logging
from hfutils.operate import download_file_to_file, get_hf_client, \
    upload_directory_as_archive, upload_directory_as_directory
from hfutils.utils import tqdm, TemporaryDirectory
from huggingface_hub import hf_hub_url
from huggingface_hub.utils import HfHubHTTPError, reset_sessions
from natsort import natsorted

from .pick import pick_from_package

logging.try_init_root(level=logging.INFO)


def _download_package_with_retries(src_repo: str, package: str, local_file: str,
                                   max_retries: int = 3, retry_wait_time: float = 5.0) -> bool:
    for attempt in range(max_retries):
        if os.path.exists(local_file):
            os.remove(local_file)

        try:
            download_file_to_file(
                local_file=local_file,
                repo_id=src_repo,
                repo_type='dataset',
                file_in_repo=f'packs/{package}',
            )
        except Exception as err:
            if attempt + 1 < max_retries:
                logging.warning(
                    f'Download {package!r} failed on attempt {attempt + 1}/{max_retries} - {err!r}, retry later.'
                )
                time.sleep(retry_wait_time)
            else:
                logging.exception(f'Download {package!r} failed after {max_retries} attempts, skipped.')
                return False
        else:
            return True

    return False


def _is_transient_upload_error(err: BaseException) -> bool:
    if isinstance(err, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True
    if isinstance(err, HfHubHTTPError):
        response = getattr(err, 'response', None)
        return response is not None and response.status_code >= 500
    return False


def _upload_with_retries(upload_fn, desc: str, max_retries: int = 3, retry_wait_time: float = 10.0):
    for attempt in range(max_retries):
        # Picking one pack takes tens of minutes, so the pooled connections to the hub sit idle long enough
        # to die silently on the way. Always start an upload on a fresh connection.
        reset_sessions()
        try:
            return upload_fn()
        except Exception as err:
            if attempt + 1 < max_retries and _is_transient_upload_error(err):
                logging.warning(
                    f'Upload of {desc} failed on attempt {attempt + 1}/{max_retries} - {err!r}, retry later.'
                )
                time.sleep(retry_wait_time)
            else:
                # Never skip a pack: the picked packs must reach the destination in order.
                raise


def online_pick(src_repo: str, dst_repo: str, max_time_limit: float = 5.5 * 60 * 60):
    start_time = time.time()
    hf_client = get_hf_client()
    if hf_client.file_exists(repo_id=src_repo, repo_type='dataset', filename='index.json'):
        src_index_content = hf_client.hf_hub_download(
            repo_id=src_repo,
            repo_type='dataset',
            filename='index.json'
        )
        with open(src_index_content, 'r') as f:
            src_packages = [item['filename'] for item in json.load(f)]
    else:
        src_packages = []

    if not hf_client.repo_exists(repo_id=dst_repo, repo_type='dataset'):
        hf_client.create_repo(repo_id=dst_repo, repo_type='dataset', private=True, exist_ok=True)
    if hf_client.file_exists(repo_id=dst_repo, repo_type='dataset', filename='index.json'):
        dst_index_content = hf_client.hf_hub_download(
            repo_id=dst_repo,
            repo_type='dataset',
            filename='index.json'
        )
        with open(dst_index_content, 'r') as f:
            dst_index = json.load(f)
    else:
        dst_index = []
    dst_packages = [item['filename'] for item in dst_index]

    for package in tqdm(natsorted(set(src_packages) - set(dst_packages))):
        if time.time() - start_time > max_time_limit:
            logging.warning('Time limit reached, the remaining packages will be picked by the next run.')
            break

        o_td_src = TemporaryDirectory()
        with TemporaryDirectory() as td_dst, TemporaryDirectory() as td_doc:
            zip_file = os.path.join(o_td_src.name, package)
            if not _download_package_with_retries(src_repo=src_repo, package=package, local_file=zip_file):
                o_td_src.cleanup()
                continue

            pick_from_package(zip_file, td_dst)
            o_td_src.cleanup()
            _upload_with_retries(
                lambda: upload_directory_as_archive(
                    local_directory=td_dst,
                    repo_id=dst_repo,
                    repo_type='dataset',
                    archive_in_repo=package,
                    message=f'Pick from {package!r}',
                ),
                desc=f'archive {package!r}',
            )

            dst_index.append({
                'filename': package,
                **{
                    d: len(os.listdir(os.path.join(td_dst, d)))
                    for d in os.listdir(td_dst) if os.path.isdir(os.path.join(td_dst, d))
                }
            })
            df_rows = []
            names = set()
            for item in dst_index[::-1]:
                for name in item.keys():
                    names.add(name)
            for item in dst_index[::-1]:
                for name in names:
                    if name not in item:
                        item[name] = 0

            for item in dst_index[::-1]:
                row = copy.deepcopy(item)
                download_url = hf_hub_url(repo_id=dst_repo, repo_type='dataset', filename=item['filename'])
                row['download'] = f'[download]({download_url})'
                df_rows.append(row)

            df = pd.DataFrame(df_rows)
            with open(os.path.join(td_doc, 'README.md'), 'w') as f:
                print('---', file=f)
                print('license: mit', file=f)
                print('---', file=f)
                print('', file=f)
                print(df.to_markdown(index=False), file=f)
            with open(os.path.join(td_doc, 'index.json'), 'w') as f:
                json.dump(dst_index, f, indent=4, ensure_ascii=False)

            _upload_with_retries(
                lambda: upload_directory_as_directory(
                    local_directory=td_doc,
                    repo_id=dst_repo,
                    repo_type='dataset',
                    path_in_repo='.',
                    message=f'Pick from {package!r}',
                ),
                desc=f'index of {package!r}',
            )


if __name__ == '__main__':
    online_pick(
        src_repo=os.environ['HF_SRC_REPO'],
        dst_repo=os.environ['HF_DST_REPO'],
    )
