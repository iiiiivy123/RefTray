const {test}=require('node:test');
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const Identity=require('../../source/extension/douyin-identity.js');
const Adapter=require('../../source/extension/douyin.js');
const Site=require('../../source/extension/site-panel.js');
const Options=require('../../source/extension/capture-options.js');
const Reader=require('../../source/extension/page-reader.js');
const id='6961737553342991651',url='https://www.douyin.com/video/'+id;
const video='https://v1.douyinvod.com/test/video.mp4',music='https://sf1.douyinstatic.com/obj/ies-music/test.mp3';
const record=()=>({aweme_id:id,desc:'测试作品',create_time:1620905839,author:{nickname:'测试作者',sec_uid:'MS4w-test'},
 video:{play_addr:{url_list:[video]},cover:{url_list:['https://p1.douyinpic.com/cover.jpg']},duration:19000},
 music:{id_str:'6961737553342991000',title:'测试配乐',author:'音乐作者',play_url:{url_list:[music]}}});
test('Douyin URL forms preserve exact work ID and reject unrelated or malformed destinations',()=>{
 for(const input of [url,url+'?from=search','https://www.douyin.com/note/'+id,'https://www.iesdouyin.com/share/slides/'+id+'/',
  'https://m.douyin.com/share/video/'+id,'https://www.douyin.com/?modal_id='+id]){
  assert.equal(Identity.identity(input).id,id);assert.equal(Site.context(input).single,true);assert.equal(Site.context(input).site,'抖音');
 }
 assert.equal(Identity.identity(url+'?modal_id=6961737553342991999').id,'6961737553342991999');
 for(const input of ['https://douyin.com.evil.example/video/'+id,'https://www.douyin.com/user/123','https://www.douyin.com/',url+'?modal_id=',url+'?modal_id='+id+'&modal_id='+id,'https://user@www.douyin.com/video/'+id])assert.equal(Identity.identity(input),null);
 assert.equal(Identity.shortLink('https://v.douyin.com/Test123/'),true);
 assert.equal(Identity.shortLink('https://v.douyin.com.evil.example/Test123/'),false);
});
test('video and music are distinct resources; the cover is not an image post',()=>{
 const p=Adapter.parse(record(),url);assert.equal(p._media[0].url,video);assert.equal(p.images.length,0);
 assert.equal(p.has_video,true);assert.equal(p._media[0].audio_required,true);assert.equal(p._music.url,music);
 assert.equal(p._music.audio_source,'music');assert.equal(p._music.music_title,'测试配乐');assert.equal(p._music.music_id,'6961737553342991000');
 const camel={...record(),aweme_id:undefined,awemeId:id,video:{playAddr:[{src:video}],duration:19000},music:{playUrl:{urlList:[music]}}};
 assert.equal(Adapter.parse(camel,url)._media[0].url,video);
 assert.equal(Adapter.parse(camel,url)._music.url,music);
 delete camel.author;camel.authorInfo={nickname:'Illusion',secUid:'MS4w-test'};camel.desc='';camel.video.bitRateList=[{bitRate:100,playAddr:[{src:video+'?q=low'}]},{bitRate:200,playAddr:[{src:video+'?q=high'}]}];
 const pc=Adapter.parse(camel,url);assert.equal(pc.author_name,'Illusion');assert.equal(pc._media[0].url,video+'?q=high');assert.match(pc.page_title,/Illusion/);
 camel.video.bitRateList.push({bitRate:900,isH265:1,playAddr:[{src:video+'?q=hevc'}]});
 assert.equal(Adapter.parse(camel,url)._media[0].url,video+'?q=high');
});
test('photo order, caption and music survive gallery extraction, without borrowing recommendations',()=>{
 const a=record();a.aweme_type=68;a.images=[{url_list:['https://p1.douyinpic.com/first.jpg']},{display_image:{url_list:['https://p1.douyinpic.com/second.jpg']}}];
 const p=Adapter.parse(a,url);assert.deepEqual(p.images.map(i=>i.url),['https://p1.douyinpic.com/first.jpg','https://p1.douyinpic.com/second.jpg']);
 assert.equal(p.has_video,false);assert.equal(p._media.length,0);assert.equal(p._music.url,music);assert.equal(p.body_text,'测试作品');assert.match(p.canonical_url,/\/note\//);
 const other={...a,aweme_id:'6961737553342991999'};assert.deepEqual(Adapter.findRecords([{aweme_detail:a,recommendations:[other]}],id),[a]);
 assert.throws(()=>Adapter.parse(other,url),/编号/);
 a.images.push({url_list:['https://evil.example/image.jpg']});assert.throws(()=>Adapter.parse(a,url),/第 3 张/);
});
test('unknown sources and DRM never silently become successful video or BGM captures',()=>{
 const a=record();a.video.play_addr={url_list:['blob:https://www.douyin.com/fake']};delete a.music.play_url;
 const p=Adapter.parse(a,url);assert.match(p._preflightIssue,/加载/);assert.equal(p._music,null);
 a.video.is_drm=true;assert.throws(()=>Adapter.parse(a,url),/受保护/);
 for(const u of ['https://v1.douyinvod.com.evil.example/a.mp4','http://v1.douyinvod.com/a.mp4','https://127.0.0.1/a.mp4','https://v1.douyinvod.com/a.m3u8'])assert.equal(Adapter.mediaUrl(u),null);
});
test('bounded reader waits for matching loaded state, forwards OCR, and rejects page switches',async()=>{
 let reads=0,waits=0;
 const chrome={scripting:{executeScript:async req=>req.files?[]:[{result:++reads<3?{payload:null}:{payload:Adapter.parse(record(),url)}}]}};
 const reader=Reader.create({chrome,controlPoint:async()=>{},controlledWait:async()=>{waits++;}});
 const p=await reader.readPagePayload(1,{collection_mode:'text',ocr_enabled:true,include_images:true},{url});assert.equal(p.ocr_enabled,true);assert.equal(p.platform,'douyin');assert.equal(waits,2);
 chrome.scripting.executeScript=async req=>req.files?[]:[{result:{error:'页面已切换'}}];
 await assert.rejects(reader.readPagePayload(1,{}, {url}),/切换/);
 reads=0;chrome.scripting.executeScript=async req=>req.files?[]:(reads++,[{result:{payload:null}}]);
 await assert.rejects(reader.readPagePayload(1,{}, {url}),/数据尚未加载/);assert.equal(reads,16);
});
test('preflight and floating video / audio / BGM route through the same facts and preserve pure-video default',async()=>{
 const code=fs.readFileSync('source/extension/background.js','utf8');
 const part=code.slice(code.indexOf('async function inspectPage('),code.indexOf('chrome.runtime.onMessage.addListener',code.indexOf('async function inspectPage(')));
 let payload=Adapter.parse(record(),url);
 const c=vm.createContext({taskRunning:false,scanInProgress:false,taskContext:{options:{}},healthCache:null,
  chrome:{tabs:{get:async()=>({url})},storage:{local:{get:async()=>({}),remove:async()=>{}}}},ensureBackendIdle:async()=>{},reftrayHealth:async()=>({json:async()=>({})}),pagePayload:async()=>payload});
 vm.runInContext(part,c);const preview=await c.previewCollection(1,url);
 const site=Site.context(url),defaults={collection_mode:'text',ocr_enabled:true,video_action:'skip'};
 const normal=Options.quick(defaults,site,preview);assert.equal(normal.options.capture_kind,'video');assert.equal(normal.options.output_format,'original');assert.equal(normal.options.subtitle_mode,'none');
 const bgm=Options.quick(defaults,site,preview,'music');assert.equal(bgm.options.audio_source,'music');assert.equal(bgm.options.output_format,'audio');assert.equal(bgm.options.subtitle_mode,'none');
 assert.equal(Options.quick(defaults,site,preview,'audio').options.audio_source,'soundtrack');
 const musicOnly={...preview,warning:'抖音视频仍在加载',videos:0,has_video:true};
 assert.equal(Options.quick(defaults,site,musicOnly,'music').options.audio_source,'music');
 assert.throws(()=>Options.quick(defaults,site,musicOnly),/加载/);
 const gallery=record();gallery.images=[{url_list:['https://p1.douyinpic.com/first.jpg']}];payload=Adapter.parse(gallery,url);
 const photoPreview=await c.previewCollection(1,url);assert.equal(Options.quick(defaults,site,photoPreview,'music').mode,'download');
 const text=Options.quick(defaults,site,photoPreview,'text');assert.equal(text.options.ocr_enabled,true);assert.equal(text.options.include_images,true);
 assert.throws(()=>Options.quick(defaults,site,{...photoPreview,has_music:false},'music'),/配乐地址/);
 assert.throws(()=>Options.quick(defaults,site,photoPreview,'audio'),/未确认/);
});
test('videoSource selects requested audio and refuses to substitute another source',async()=>{
 const code=fs.readFileSync('source/extension/background.js','utf8');const part=code.slice(code.indexOf('async function videoSource('),code.indexOf('async function browserYouTubeCaptions('));
 let p=Adapter.parse(record(),url);const c=vm.createContext({URL,readPagePayload:async()=>p});vm.runInContext(part,c);
 assert.equal((await c.videoSource({url},{output_format:'audio',audio_source:'music'})).url,music);
 assert.equal((await c.videoSource({url},{output_format:'audio',audio_source:'soundtrack'})).url,video);
 p._music=null;await assert.rejects(c.videoSource({url},{output_format:'audio',audio_source:'music'}),/未改为/);
});
