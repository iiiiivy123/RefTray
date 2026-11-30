// Read loaded, exactly identified Douyin works. No network interception or task ownership.
(() => {
 const Identity=globalThis.CollectorDouyinIdentity||(typeof require==='function'?require('./douyin-identity.js'):null);
 const cdns=/(^|\.)(douyinvod\.com|douyinpic\.com|douyinstatic\.com|byteimg\.com|bytecdn\.cn|douyin\.com|iesdouyin\.com|amemv\.com|snssdk\.com)$/;
 function mediaUrl(value){
  try{const u=new URL(value);return u.protocol==='https:'&&!u.username&&!u.password&&!u.port&&cdns.test(u.hostname)&&!/\.(m3u8|mpd)(?:$|[?#])/i.test(u.href)?u.href:null;}catch(_){return null;}
 }
 function urls(value){
  const list=typeof value==='string'?[value]:Array.isArray(value)?value:value?.url_list||value?.urlList||[value?.url||value?.src];
  return [...new Set((Array.isArray(list)?list:[list]).map(v=>mediaUrl(typeof v==='string'?v:v?.src||v?.url)).filter(Boolean))];
 }
 const first=value=>urls(value)[0];
 const loading=message=>Object.assign(new Error(message),{code:'DOUYIN_LOADING'});
 const recordId=value=>Identity.digits(value?.aweme_id)||Identity.digits(value?.awemeId);
 function findRecords(roots,id){
  const stack=[...roots],seen=new WeakSet(),found=[];let visits=0;
  while(stack.length&&visits++<16000){
   const v=stack.pop();if(!v||typeof v!=='object'||seen.has(v))continue;seen.add(v);
   if(recordId(v)===id&&(v.video||v.images||v.image_post_info||v.imagePostInfo)){found.push(v);continue;}
   for(const [key,child] of Object.entries(v).slice(0,600))if(!['return','stateNode','alternate','_owner'].includes(key)&&child&&typeof child==='object')stack.push(child);
  }
  return found;
 }
 function parse(record,expected){
  const target=Identity.identity(expected);if(!target||recordId(record)!==target.id)throw Error('抖音作品编号不一致，未保存其他作品');
  const images=[record.images,record.image_post_info?.images,record.imagePostInfo?.images].find(v=>Array.isArray(v)&&v.length)||[];
  const gallery=images.length>0||[2,68,150].includes(Number(record.aweme_type??record.awemeType))||record.isSlides===true||target.kind==='images';
  const canonical_url='https://www.douyin.com/'+(gallery?'note/':'video/')+target.id;
  const author=record.author||record.authorInfo||{},video=record.video||{},music=record.music||{};
  if(video.is_drm||video.isDrm||video.drm_type)throw Error('该抖音视频使用受保护媒体，无法保存');
  const body_text=String(record.desc||record.caption||'').slice(0,100000);
  const page_title=body_text.slice(0,160)||String(record.itemTitle||'').slice(0,160)||((author.nickname||author.nickName||'抖音作品')+' '+target.id);
  const sec=author.sec_uid||author.secUid;
  const base={canonical_url,page_title,platform:'douyin',author_name:String(author.nickname||author.nickName||'').slice(0,200),author_url:typeof sec==='string'&&/^[\w-]{5,200}$/.test(sec)?'https://www.douyin.com/user/'+sec:null};
  const cover_url=first(video.origin_cover||video.originCover)||first(video.cover);
  // Prefer the best AVC source the bundled tools can copy without an optional encoder.
  const needsConversion=v=>Number(v.is_h265??v.isH265)===1||/hevc|h265|av1/i.test(v.video_format||v.videoFormat||v.format||'');
  const variants=[...(video.bit_rate||video.bitRate||video.bitRateList||[])].sort((a,b)=>Number(needsConversion(a))-Number(needsConversion(b))||(b.bit_rate||b.bitRate||0)-(a.bit_rate||a.bitRate||0));
  const selected=variants.find(v=>first(v.play_addr||v.playAddr));
  const source=first(selected?.play_addr||selected?.playAddr)||first(video.play_addr||video.playAddr);
  const hasVideo=!gallery;
  const media=hasVideo&&source?[{...base,kind:'video',url:source,audio_required:true,cover_url,quality:selected&&!needsConversion(selected)?'网页可用 H.264 最高码率':'网页可用视频源',duration:Number(video.duration||record.duration||0)/1000}]:[];
  const pictureList=gallery?images.map((item,index)=>{
   const url=first(item.display_image||item.displayImage)||first(item)||first(item.download_url_list||item.downloadUrlList);
   if(!url)throw loading('抖音图集第 '+(index+1)+' 张图片未加载完整，请稍后重试');
   return {url,width:Number(item.width)||null,height:Number(item.height)||null,role:'body',alt:'图片 '+(index+1)};
  }):[];
  if(gallery&&!pictureList.length)throw loading('抖音图集仍在加载，未取得正文图片');
  const music_url=first(music.play_url||music.playUrl);
  const musicId=Identity.digits(music.id_str)||Identity.digits(music.idStr)||Identity.digits(music.id);
  const musicSource=music_url?{...base,kind:'audio',url:music_url,cover_url:first(music.cover_large||music.coverLarge)||cover_url,
   audio_source:'music',music_id:musicId||'',music_title:String(music.title||'').slice(0,300),music_author:String(music.author||'').slice(0,200),
   resolver_warning:'帖子配乐可能是作者原声，未进行人声分离'}:null;
  const published=Number(record.create_time??record.createTime);
  const warnings=images.some(i=>i.video||i.live_photo||i.livePhoto)?['此图集含实况图片，本次提取静态原图；实况片段尚未支持']:[];
  return {...base,body_text,images:pictureList,has_video:hasVideo,video_count:hasVideo?1:0,_media:media,_music:musicSource,
   published_at:published>0&&published<4102444800?new Date(published*1000).toISOString():null,
   _preflightIssue:hasVideo&&!source?'抖音视频仍在加载，未取得当前作品播放源':'',extraction_warnings:warnings,
   comments:[],comments_status:'抖音暂未支持评论采集'};
 }
 function extract(expected){
  const target=Identity.identity(expected),current=Identity.identity(location.href);
  if(!target||current?.id!==target.id)throw Error('请打开具体抖音作品；页面可能已经切换');
  const roots=[];
  for(const key of ['_ROUTER_DATA','RENDER_DATA','__INITIAL_STATE__','__NEXT_DATA__','SSR_HYDRATED_DATA']){
   const value=globalThis[key];if(value&&typeof value==='object')roots.push(value);
  }
  let bytes=0;
  for(const script of document.querySelectorAll('#RENDER_DATA,script[type="application/json"],#__NEXT_DATA__')){
   const body=script.textContent||'';bytes+=body.length;if(bytes>8000000)break;
   try{roots.push(JSON.parse(script.id==='RENDER_DATA'?decodeURIComponent(body):body));}catch(_){}
  }
  // React props are used on the current desktop CSR page; exact aweme ID is still mandatory.
  const nodes=[document.body,...Array.from(document.querySelectorAll('[data-e2e],video,main,[role="dialog"]')).slice(0,350)];
  for(const node of nodes){
   if(!node)continue;
   for(const key of Object.keys(node))if(key.startsWith('__reactProps$'))roots.push(node[key]);
   const key=Object.keys(node).find(k=>k.startsWith('__reactFiber$'));let fiber=key&&node[key];
   for(let i=0;fiber&&i<10;i++,fiber=fiber.return)if(fiber.memoizedProps)roots.push(fiber.memoizedProps);
  }
  const records=findRecords(roots,target.id);if(!records.length)return null;
  let result,error;
  for(const record of records){
   try{const parsed=parse(record,expected);if(!result||parsed._media.length+parsed.images.length>result._media.length+result.images.length)result=parsed;
    if(result&&!result._music&&parsed._music)result._music=parsed._music;
   }catch(e){error=e;}
  }
  if(!result)throw error||Error('抖音作品数据不完整');
  return result;
 }
 const api={parse,extract,findRecords,mediaUrl};globalThis.CollectorDouyin=api;
 if(typeof module!=='undefined')module.exports=api;
})();
