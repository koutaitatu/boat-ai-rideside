self.addEventListener('push',event=>{
  let data={};
  try{data=event.data?event.data.json():{};}catch(_){data={body:event.data?event.data.text():'KRESTIVA AIからお知らせ'};}
  const title=data.title||'KRESTIVA AI';
  const options={
    body:data.body||'展示情報が更新されました。',
    tag:data.tag||'krestiva-ai-update',
    renotify:true,
    data:{url:data.url||'/'},
    badge:'/static/notification-badge.svg',
    icon:'/static/notification-icon.svg'
  };
  event.waitUntil(self.registration.showNotification(title,options));
});
self.addEventListener('notificationclick',event=>{
  event.notification.close();
  const target=new URL(event.notification.data?.url||'/',self.location.origin).href;
  event.waitUntil(clients.matchAll({type:'window',includeUncontrolled:true}).then(list=>{
    for(const client of list){
      if(new URL(client.url).origin===self.location.origin)return client.focus().then(()=>client.navigate(target));
    }
    return clients.openWindow(target);
  }));
});
self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));
self.addEventListener('activate',event=>event.waitUntil(self.clients.claim()));
