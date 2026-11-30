// Pure URL identity shared by popup, floating routing and the page reader.
(() => {
 const hosts=new Set(['douyin.com','www.douyin.com','m.douyin.com','iesdouyin.com','www.iesdouyin.com']);
 const digits=value=>typeof value==='string'&&/^\d{10,22}$/.test(value)?value:null;
 function identity(value){
  try{
   const u=new URL(value);if(u.protocol!=='https:'||u.username||u.password||u.port)return null;
   if(!hosts.has(u.hostname))return null;
   const path=u.pathname.match(/^\/(?:share\/)?(video|note|slides)\/(\d{10,22})\/?$/);
   const modal=u.searchParams.getAll('modal_id');
   if(modal.length>1||modal.length&&!digits(modal[0]))return null;
   // A modal is the visible work, including when opened over another video page.
   const id=modal[0]||path?.[2];if(!id)return null;
   return {id,kind:modal.length?'unknown':path[1]==='video'?'video':'images'};
  }catch(_){return null;}
 }
 function shortLink(value){try{const u=new URL(value);return u.protocol==='https:'&&u.hostname==='v.douyin.com'&&!u.username&&!u.password&&!u.port&&/^\/[\w-]+\/?$/.test(u.pathname);}catch(_){return false;}}
 const api={identity,shortLink,digits};globalThis.CollectorDouyinIdentity=api;
 if(typeof module!=='undefined')module.exports=api;
})();
