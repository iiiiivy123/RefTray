"""Download ordinary, public video files. No cookie export, playlist or DRM handling."""
import hashlib
import json
import secrets
import threading
import time
import shutil
import tempfile
from . import bilibili_media
from .media_transfer import candidates, transfer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request
from .image_download import public_opener
from urllib.response import addinfourl
from .catalog import fingerprint

from .storage import safe
from .destinations import resolve_destination, text_assets, note_media_layout
from .catalog import Catalog
from . import destination_layout
from .retention import prune_finished, STATUS_LIMIT, STATUS_TTL
from .media_urls import validate_file_url as validate_url, SafeRedirect, host_matches, PLATFORM_CDNS

MAX_BYTES = 1048576 * 1048576


def video_type(data):
    if len(data) >= 12 and data[4:8] == b'ftyp':
        if data[8:12] in (b'avif', b'avis', b'heic', b'heix', b'mif1', b'msf1'):
            raise ValueError('返回的是图片，不是视频')
        return '.mp4', 'video/mp4'
    if data.startswith(b'\x1a\x45\xdf\xa3'):
        return '.webm', 'video/webm'
    raise ValueError('返回内容不是 MP4/WebM 视频，可能是验证页面或分段流；未保存为视频')


def audio_type(data):
    # Accept audio containers only for an explicit audio task; the local decoder validates the full file.
    if data.startswith(b'ID3') or len(data) >= 3 and data[0] == 0xff and data[1] & 0xe0 == 0xe0 and data[1] & 0x06:
        return '.mp3', 'audio/mpeg'
    if len(data) >= 2 and data[0] == 0xff and data[1] & 0xf6 == 0xf0:
        return '.aac', 'audio/aac'
    if data.startswith(b'fLaC'): return '.flac', 'audio/flac'
    if data.startswith(b'OggS'): return '.ogg', 'audio/ogg'
    return video_type(data)


def file_digest(path, checkpoint):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(128 * 1024):
            checkpoint()
            digest.update(chunk)
    return digest


class VideoDownloads:
    def __init__(self, catalog=None):
        self.catalog = catalog
        self.jobs = {}
        self.assets = {}
        self.lock = threading.Lock()

    def busy(self):
        with self.lock:
            return any(job['status'] in ('running', 'paused') for job in self.jobs.values())

    def start(self, root: Path, value):
        if value.trim_start or value.trim_end:
            from .media_output import conversion_component
            conversion_component(('aac',) if value.output_format == 'audio' else ('libx264', 'aac'))
        with self.lock:
            prune_finished(self.jobs)
            for key, asset in list(self.assets.items()):
                if time.monotonic() - asset.get('created_at', time.monotonic()) > STATUS_TTL:
                    self.assets.pop(key, None)
            if any(job['status'] in ('running', 'paused') for job in self.jobs.values()):
                raise ValueError('已有视频下载任务，请先停止或等待完成')
            job_id = secrets.token_urlsafe(24)
            self.jobs[job_id] = dict(status='running', stage='connecting', bytes=0, total=None, percent=None, message='正在连接视频源…', control='running')
        threading.Thread(target=self._run, args=(job_id, root, value), daemon=True).start()
        return job_id

    def status(self, job_id):
        with self.lock:
            prune_finished(self.jobs)
            job = self.jobs[job_id]
            return {k: v for k, v in job.items() if k not in ('control', 'finished_at')}

    def control(self, job_id, action):
        if action not in ('running', 'paused', 'stopped'):
            raise ValueError('无效控制命令')
        with self.lock:
            job = self.jobs[job_id]
            if job['status'] not in ('running', 'paused'):
                return
            previous = job['control']
            job['control'] = action
            job['status'] = 'paused' if action == 'paused' else 'running'
            if previous != action:
                job['message'] = {'paused': '下载已暂停', 'running': '正在恢复下载…', 'stopped': '正在停止下载…'}[action]

    def request_stop_all(self):
        """Queue cancellation; busy stays true until each worker acknowledges cleanup."""
        with self.lock:
            for job in self.jobs.values():
                if job['status'] in ('running', 'paused'):
                    job.update(control='stopped', status='running', message='正在停止下载…')

    def _point(self, job_id):
        while True:
            with self.lock:
                job = self.jobs[job_id]
                if job['control'] == 'stopped':
                    raise InterruptedError('下载已停止；未完成的临时视频已清理')
                paused = job['control'] == 'paused'
            if not paused:
                return
            time.sleep(.2)

    def _update(self, job_id, **values):
        with self.lock:
            if values.get('status') in ('completed', 'failed', 'stopped'):
                values['finished_at'] = time.monotonic()
            self.jobs[job_id].update(values)

    def _run(self, job_id, root, value):
        temporary = None
        workspace = None
        converted = None
        subtitle_error = None
        media_warning = None
        preview_warning = ''
        audio_present = None
        saved_path = None
        created_directories = []
        try:
            if value.audio_source == 'music':
                from .source_identity import douyin_source
                if value.output_format != 'audio' or not douyin_source(value.canonical_url) or not host_matches(urlsplit(value.url).hostname, PLATFORM_CDNS['douyin']):
                    raise ValueError('帖子配乐必须绑定当前抖音作品，并选择音频格式')
            resolved = value.media_kind == 'resolved'
            if resolved and (not value.resolver_id or value.audio_url):
                raise ValueError('成熟下载器缺少有效预检记录')
            is_bili=host_matches(urlsplit(value.url).hostname, PLATFORM_CDNS['bilibili'])
            youtube = value.media_kind == 'youtube-dash'
            if youtube:
                from .source_identity import canonical
                if canonical(value.canonical_url)[1] != 'youtube' or not value.audio_url:
                    raise ValueError('YouTube分轨必须绑定具体视频和完整音轨')
            if (value.audio_url and not youtube or is_bili or value.media_kind.startswith('bilibili')):
                source=urlsplit(value.canonical_url)
                import re
                if source.hostname not in ('www.bilibili.com','bilibili.com') or not re.fullmatch(r'/video/BV[\da-zA-Z]{10}/?',source.path):
                    raise ValueError('B站视频必须绑定明确的原始稿件')
                if value.media_kind not in ('bilibili-dash','bilibili-file','bilibili-audio') or (value.media_kind=='bilibili-dash')!=bool(value.audio_url) or (value.media_kind=='bilibili-audio' and (value.output_format!='audio' or not is_bili)):
                    raise ValueError('B站视频轨道信息不完整')
                bilibili_media.executables()
            derived = value.output_format != 'original' or value.trim_start or value.trim_end
            asset_key = value.url + (f'#collector-{value.output_format}-{value.trim_start}-{value.trim_end}' if derived else '')
            from .video_cache import key as output_key, complete_cached
            reuse_key = output_key(value)
            cached = self.catalog.cached(reuse_key) if self.catalog and value.duplicate_policy != 'refresh' else None
            cached = complete_cached(cached, value)
            processed = bool(cached)
            if not cached and self.catalog and value.duplicate_policy != 'refresh' and not is_bili and not resolved:
                cached = self.catalog.cached(value.url)
                cached = complete_cached(cached, value)
            cached_gif = bool(cached and value.output_format == 'gif' and cached.suffix.lower() == '.gif')
            url = value.url if cached or resolved else validate_url(value.url)
            directory, _, page_id = resolve_destination(root, value)
            reading_directory = directory
            if value.collection_mode == 'text' and not note_media_layout(value): directory = text_assets(directory, value, page_id) / '视频'
            created_directories = destination_layout.create_media_directory(directory) if destination_layout.enabled(value) else []
            directory.mkdir(parents=True, exist_ok=True)
            batch_directory = destination_layout.batch_directory(reading_directory, value)
            batch_result = {'batch_directory':str(batch_directory)} if batch_directory else {}
            if resolved and not processed:
                from .segmented_media import download
                workspace = tempfile.TemporaryDirectory(prefix='.media-', dir=directory)
                limit = min(MAX_BYTES, value.max_video_mb * 1048576)
                if value.approved_bytes is not None:
                    limit = min(limit, value.approved_bytes)
                def downloaded(count, details):
                    total = details.get('total')
                    received = details.get('bytes', count)
                    percent = min(100,received/total*100) if isinstance(total,(int,float)) and total>0 else None
                    track = f" · 轨道 {details['track']}/{details['tracks']}" if details.get('tracks',0)>1 else ''
                    size = f'{received/1048576:.1f} MB' + (f' / {total/1048576:.1f} MB' if total else ' · 总大小未知')
                    self._update(job_id, stage='downloading', bytes=count, total=total, transfer={'bytes':received,'total':total,'track':details.get('track',1),'tracks':details.get('tracks',1)}, percent=percent, message='正在下载视频'+track+' · '+size)
                cached = download(value.resolver_id, value.canonical_url, value.url, workspace.name,
                                  limit, value.min_free_mb * 1048576, lambda: self._point(job_id),
                                  downloaded,
                                  lambda: self.jobs[job_id]['control'],
                                  phase=lambda stage, message: self._update(job_id, stage=stage, percent=None, message=message))
            if value.audio_url and not processed:
                workspace=tempfile.TemporaryDirectory(prefix='.bili-',dir=directory)
                tracks=[];downloaded=0;limit=min(MAX_BYTES,value.max_video_mb*1048576)
                for index,track_url in enumerate((value.url,value.audio_url)):
                    host=urlsplit(track_url).hostname or ''
                    domains=PLATFORM_CDNS['youtube' if youtube else 'bilibili']
                    if not any(host==h or host.endswith('.'+h) for h in domains):
                        raise ValueError('分轨来源与作品平台不一致')
                    validate_url(track_url)
                    target=Path(workspace.name)/f'track-{index}.mp4'
                    backups=value.backup_urls if index==0 else value.audio_backup_urls
                    urls=candidates(track_url,backups,'youtube' if youtube else 'bilibili')
                    remaining=limit-downloaded
                    if value.approved_bytes is not None:remaining=min(remaining,value.approved_bytes-downloaded)
                    label='视频' if index==0 else '音频'
                    def track_progress(count,total):
                        self._update(job_id,stage='downloading',bytes=downloaded+count,total=None,transfer={'bytes':count,'total':total,'track':index+1,'tracks':2},
                                     percent=min(100,count/total*100) if total else None,
                                     message=f'下载{label}轨道 {index+1}/2 · {count/1048576:.1f} MB')
                    count,*_=transfer(target,urls,
                        open_source=lambda source:public_opener(SafeRedirect()).open(Request(source,headers=bilibili_media.source_headers(source)),timeout=12),
                        checkpoint=lambda:self._point(job_id),sniff=video_type,limit=remaining,progress=track_progress,
                        switching=lambda:self._update(job_id,stage='downloading',percent=None,message=f'原线路中断，换备用线路重新下载当前{label}轨道…'))
                    downloaded+=count
                    tracks.append(target)
                cached=Path(workspace.name)/'merged.mp4'
                self._update(job_id,stage='processing',percent=None,message='音视频已下载，正在合并并检查完整性…')
                bilibili_media.mux(*tracks,cached,lambda:self._point(job_id))
                if cached.stat().st_size>limit:raise ValueError('合并视频超过文件大小限制')
            temporary = directory / f'.video-{job_id}.part'
            opener = public_opener(SafeRedirect())
            self._point(job_id)
            limit = min(MAX_BYTES, value.max_video_mb * 1048576)
            transfer_limit=limit
            if not resolved and not cached_gif and not value.audio_url and value.approved_bytes is not None:
                transfer_limit=min(transfer_limit,value.approved_bytes)
            if cached:
                urls=[url]
                open_source=lambda _:addinfourl(cached.open('rb'),{'Content-Length':str(cached.stat().st_size)},url,code=200)
            else:
                from .source_identity import canonical
                platform=canonical(value.canonical_url)[1] if value.backup_urls else ''
                urls=candidates(url,value.backup_urls,platform)
                open_source=lambda source:opener.open(Request(source,headers=bilibili_media.source_headers(source)),timeout=12)
            def sniff(chunk):
                return ('.gif','image/gif') if value.output_format=='gif' and chunk.startswith((b'GIF87a',b'GIF89a')) else audio_type(chunk) if value.output_format=='audio' else video_type(chunk)
            def file_progress(count,total):
                self._update(job_id,stage='processing' if cached else 'downloading',bytes=count,total=total or None,transfer={'bytes':count,'total':total or None,'track':1,'tracks':1},
                    percent=min(100,int(count/total*100)) if total else None,
                    message=('正在整理本地视频 ' if cached else '正在下载视频 ')+f'{count/1048576:.1f} MB'+(f' / {total/1048576:.1f} MB' if total else ' · 总大小未知'))
            received,digest,suffix,mime,expected=transfer(temporary,urls,open_source=open_source,
                checkpoint=lambda:self._point(job_id),sniff=sniff,limit=transfer_limit,progress=file_progress,
                switching=lambda:self._update(job_id,stage='downloading',percent=None,message='原线路中断，换备用线路重新下载当前媒体…'))
            if value.output_format == 'gif' and suffix != '.gif':
                from .gif_media import convert
                converted = directory / f'.gif-{job_id}.gif'
                self._update(job_id, stage='processing', percent=None, message='正在转换为 GIF 动图…')
                convert(temporary, converted, lambda: self._point(job_id), value.min_free_mb)
                temporary.unlink()
                temporary = converted
                digest = file_digest(temporary, lambda: self._point(job_id))
                received = temporary.stat().st_size
                suffix, mime = '.gif', 'image/gif'
            if is_bili:
                tracks=bilibili_media.inspect(temporary).get('streams',[])
                if not any(t.get('codec_type')=='audio' for t in tracks):
                    raise ValueError('B站结果缺少有效音轨，未保存为音频或完整视频')
                if value.output_format!='audio' and not any(t.get('codec_type')=='video' for t in tracks):
                    raise ValueError('B站结果缺少视频，未当作完整视频保存')
            if value.output_format == 'audio' and self.catalog:
                from .history_preview import remember_audio_cover
                self._point(job_id)
                preview_warning = remember_audio_cover(self.catalog, value, temporary if not processed and mime.startswith('video/') and value.media_kind != 'bilibili-audio' else None)
                self._point(job_id)
            original_music = (value.output_format == 'audio' and value.audio_source == 'music'
                              and suffix == '.mp3' and not (value.trim_start or value.trim_end))
            if original_music:
                from .media_output import validate_original_audio
                self._update(job_id, stage='processing', percent=None, message='正在校验配乐原文件…')
                validate_original_audio(temporary, lambda: self._point(job_id))
                audio_present = True
            if processed and mime != 'image/gif' and not original_music:
                from .media_output import trimmed_cues
                duration = float(bilibili_media.inspect(temporary)['format']['duration'])
                value.subtitle_cues = trimmed_cues(value.subtitle_cues, value.trim_start, value.trim_start + duration)
                suffix, mime = ('.m4a', 'audio/mp4') if value.output_format == 'audio' else ('.mp4', 'video/mp4')
            if not processed and mime != 'image/gif' and not original_music:
                from .media_output import transform, trimmed_cues
                converted = directory / (f'.output-{job_id}' + ('.m4a' if value.output_format == 'audio' else '.mp4'))
                self._update(job_id, stage='processing', percent=None, message='正在提取音频…' if value.output_format == 'audio' else '正在检查并统一为 MP4（H.264/AAC）…')
                duration = transform(temporary, converted, value, lambda: self._point(job_id))
                value.subtitle_cues = trimmed_cues(value.subtitle_cues, value.trim_start, duration-value.trim_end)
                temporary.unlink()
                temporary = converted
                suffix, mime = ('.m4a', 'audio/mp4') if value.output_format == 'audio' else ('.mp4', 'video/mp4')
                digest = file_digest(temporary, lambda: self._point(job_id))
                received = temporary.stat().st_size
                if received > limit:
                    raise ValueError('处理结果超过文件大小限制')
            if mime.startswith('video/') and (value.audio_required or (urlsplit(value.canonical_url).hostname or '').lower() in ('x.com','www.x.com','twitter.com','www.twitter.com','xiaohongshu.com','www.xiaohongshu.com','rednote.com','www.rednote.com')):
                audio_present=any(s.get('codec_type')=='audio' for s in bilibili_media.inspect(temporary).get('streams',[]))
                if value.audio_required and not audio_present:
                    raise ValueError('原视频标记有声音，但下载结果缺少音轨；未保存为完整视频，请刷新原帖后重试')
                if not audio_present:
                    media_warning='文件已保存，但没有音轨；尚未确认原帖是否无声，不能认定完整成功。网页静音不会删除下载音轨。'
            self._update(job_id, stage='processing', percent=None, message='正在校验并准备保存…')
            title = value.page_title or '视频'
            if value.output_format == 'audio':
                from .source_identity import douyin_source
                if douyin_source(value.canonical_url):
                    title = ('配乐-' + (value.music_title or title)) if value.audio_source == 'music' else '视频声音-' + title
            filename = (safe(title)[:100] + '_' + digest.hexdigest()[:8] if suffix != '.gif' else 'animation_' + digest.hexdigest()[:16]) + suffix
            destination = directory / filename
            if destination.resolve().parent != directory.resolve():
                raise ValueError('视频目标路径无效')
            duplicate = destination.is_file() and fingerprint(destination) == digest.hexdigest()
            if destination.exists() and not duplicate:
                destination = directory / ('video_' + digest.hexdigest()[:16] + '_' + secrets.token_hex(4) + suffix)
                filename = destination.name
            if duplicate:
                temporary.unlink()
            else:
                temporary.replace(destination)
            saved_path = destination
            if value.subtitle_mode != 'only':
                destination_layout.commit(reading_directory, value)
            subtitle_file = None
            if value.subtitle_mode != 'none' and mime.startswith('video/'):
                from .subtitles import save as save_subtitles
                self._update(job_id, stage='processing', percent=None, message='视频已保存，正在提取字幕和 Markdown…')
                try:
                    subtitle_file, subtitle_origin = save_subtitles(destination, directory, value.subtitle_cues, lambda: self._point(job_id), value)
                except InterruptedError:
                    if value.subtitle_mode == 'only':
                        raise
                    subtitle_error = '视频已保留，字幕/MD处理已停止'
                except Exception as exc:
                    if value.subtitle_mode == 'only':
                        raise ValueError(f'文字稿 MD 未生成：{exc}；未额外保留本次视频') from exc
                    subtitle_error = f'视频已保留，字幕/MD未完成：{exc}'
                finally:
                    if value.subtitle_mode == 'only' and not duplicate:
                        destination.unlink(missing_ok=True)
                if value.subtitle_mode == 'only' and not subtitle_file:
                    raise ValueError('文字稿 MD 未生成；未额外保留本次视频')
                if value.subtitle_mode == 'only' and subtitle_file:
                    # Delete only the new output, never a pre-existing duplicate.
                    if not duplicate:
                        destination.unlink(missing_ok=True)
                    md = subtitle_file.with_suffix('.md')
                    saved_path = md
                    destination_layout.commit(reading_directory, value)
                    mime = 'text/markdown'
                    if self.catalog:
                        self.catalog.record(value.canonical_url,value.page_title,value.author_name,'text',reading_directory,[str(p.relative_to(reading_directory)) for p in (md,)],{'text':True,'category':'text'})
                    self._update(job_id,status='completed',percent=100,message='文字稿 MD 已保存',result={**batch_result,'path':str(md),'directory':str(reading_directory),'relative_file':str(md.relative_to(reading_directory)),'mime':'text/markdown','subtitle_source':subtitle_origin,'duplicate':False})
                    return
            self._update(job_id, stage='saving', percent=None, message='正在保存来源记录…')
            record = {'source_url': value.canonical_url, 'page_title': value.page_title,
                      'file': filename, 'sha256': digest.hexdigest(), 'bytes': received}
            record.update(download_method=value.media_kind, audio_present=audio_present, resolver_warning=value.resolver_warning)
            if value.output_format == 'audio':
                record.update(audio_source=value.audio_source, music_id=value.music_id, music_title=value.music_title, music_author=value.music_author)
            if subtitle_file:
                record.update(subtitle_file=subtitle_file.name, subtitle_source=subtitle_origin)
            sidecar = destination.parent / '_来源记录' / destination.with_suffix('.json').name
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            temp_meta = sidecar.with_suffix('.json.tmp')
            temp_meta.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
            temp_meta.replace(sidecar)
            destination_layout.commit(reading_directory, value)
            if self.catalog:
                try:
                    self.catalog.register_asset(asset_key, destination, digest.hexdigest())
                    self.catalog.register_asset(reuse_key, destination, digest.hexdigest())
                    self.catalog.record(value.canonical_url, value.page_title, value.author_name or value.board_name,
                                        value.collection_mode, reading_directory, [str(destination.relative_to(reading_directory))]+([str(p.relative_to(reading_directory)) for p in (subtitle_file,subtitle_file.with_suffix('.md'))] if subtitle_file else []), {'videos': mime.startswith('video/'), 'images': mime == 'image/gif', 'category': 'batch' if value.capture_scope == 'batch' or value.capture_scope is None and (value.author_url or value.board_url) else 'images' if mime == 'image/gif' else 'video'})
                except Exception as exc:
                    media_warning = '；'.join(w for w in (media_warning, f'文件及来源记录已保存，采集历史登记失败：{exc}') if w)
                    record.update(catalog_status='failed', catalog_error=str(exc)[:500])
                    temp_meta.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
                    temp_meta.replace(sidecar)
            asset_id = secrets.token_urlsafe(32)
            with self.lock:
                self.assets[asset_id] = dict(path=destination, mime=mime, page={k: getattr(value, k) for k in ('canonical_url','page_title','author_url','author_name','board_url','board_name','list_url','list_kind','list_name','list_owner','layout','destination','collection_mode','ocr_enabled','directory_schema','capture_scope','capture_kind')})
                self.assets[asset_id]['created_at'] = time.monotonic()
                while len(self.assets) > STATUS_LIMIT:
                    self.assets.pop(next(iter(self.assets)))
            warning='；'.join(w for w in (media_warning,subtitle_error) if w)
            self._update(job_id, status='completed', percent=100, message=warning or ('GIF 动图已保存' if mime == 'image/gif' else '音频已保存' if mime.startswith('audio/') else '视频、字幕和MD已保存' if subtitle_file else '视频已保存'), result={**batch_result,'preview_warning':preview_warning,'asset_id': asset_id, 'mime': mime, 'path': str(destination), 'directory':str(reading_directory), 'relative_file':str(destination.relative_to(reading_directory)), 'duplicate': duplicate, 'page': self.assets[asset_id]['page'], 'partial':bool(warning), 'warning':warning, 'audio_present':audio_present, 'subtitle_file':str(subtitle_file) if subtitle_file else None, 'subtitle_source':subtitle_origin if subtitle_file else None})
        except InterruptedError as exc:
            if saved_path is not None and saved_path.is_file():
                self._saved_partial(job_id, saved_path, reading_directory, mime, exc)
            else:
                self._update(job_id, status='stopped', message=str(exc))
        except HTTPError as exc:
            self._update(job_id, status='failed', message=f'视频源拒绝下载（HTTP {exc.code}）。未绕过站点限制，请确认该视频允许下载。')
        except Exception as exc:
            if saved_path is not None and saved_path.is_file():
                self._saved_partial(job_id, saved_path, reading_directory, mime, exc)
            else:
                self._update(job_id, status='failed', message=f'下载失败：{exc}')
        finally:
            if converted is not None and converted.exists():
                converted.unlink(missing_ok=True)
            if temporary is not None and temporary.exists():
                temporary.unlink(missing_ok=True)
            if workspace is not None:
                workspace.cleanup()
            destination_layout.clean_empty(created_directories)

    def _saved_partial(self, job_id, path, directory, mime, error):
        warning = f'文件已保存，收尾未完成：{error}'
        self._update(job_id, status='completed', percent=100, message=warning,
                     result={'path':str(path), 'directory':str(directory),
                             'relative_file':str(path.relative_to(directory)), 'mime':mime,
                             'partial':True, 'warning':warning})
