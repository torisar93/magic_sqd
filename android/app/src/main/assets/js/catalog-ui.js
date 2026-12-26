/* Shared presentation for the isolated Windows and Android LAB builds. */
(() => {
  const n=(tag,cls,text)=>{const x=document.createElement(tag);x.className=cls||'';if(text)x.textContent=text;return x;};
  const icons={log:'M4 4h16v12H9l-5 4V4Zm4 5h8M8 12h5',back:'m14 5-7 7 7 7',chevron:'m9 5 7 7-7 7',book:'M12 5v15M3 4c4-1 6 0 9 1 3-1 5-2 9-1v15c-4-1-6 0-9 1-3-1-5-2-9-1V4Z',copy:'M8 8h12v13H8V8ZM4 16V3h12',close:'m6 6 12 12M6 18 18 6',check:'m5 12 4 4L19 6',apps:'M3 3h7v7H3V3Zm11 0h7v7h-7V3ZM3 14h7v7H3v-7Zm11 0h7v7h-7v-7Z'};
  const icon=(name)=>{if(window.AppIcons)return AppIcons.icon(name);const x=n('span','ui-icon');x.setAttribute('aria-hidden','true');x.innerHTML=`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="${icons[name]||icons.apps}"/></svg>`;return x;};
  function image(src,name,cls,spec){const wrap=n('div',cls);if(spec&&window.Catalog09)return Catalog09.bind(wrap,{...spec,original:src,alt:name},()=>icon('apps'));if(src){const i=n('img');i.src=window.Catalog09?.originalUrl(src)||src;i.alt=name;i.draggable=false;i.addEventListener('error',()=>{i.replaceWith(icon('apps'));},{once:true});wrap.append(i);}else wrap.append(icon('apps'));return wrap;}
  const statusNames={green:'Актуально',yellow:'Требует проверки',red:'Способ не работает',blue:'Обновлено'};
  // Ранний доступ (вариант 1, владелец 2026-10-05; стили — css/early_access.css): без подписки модель под замком,
  // подписчику — «таблетка» (renderPills ниже). item.early={locked} у карточки, early_open_at/early_locked у версий в detail().
  const lockIcon=()=>{const x=n('span','ui-icon early-lock');x.setAttribute('aria-hidden','true');x.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>';return x;};
  // «Таблетки» под названием (владелец 2026-10-05, вариант 5): «★ ранний доступ» (без подписки — с замком) и
  // «✓ офлайн» / «↻ обновить» — модель скачана заранее (js/offline.js), обновить — жёлтым, не цветом Boosty.
  // Рядом с ранним доступом офлайн — одним значком, чтобы обе влезли в строку. item.offline — версии модели.
  const pillSvg={star:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2l2.9 6.26L22 9.27l-5 4.87L18.2 21 12 17.77 5.8 21 7 14.14l-5-4.87 7.1-1.01L12 2z"/></svg>',lock:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>',done:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12.5 4.5 4.5L19 7"/></svg>',update:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.6-5.9"/><path d="M20 4v5h-5"/></svg>'};
  const offlineOf=(versions)=>{const s=(versions||[]).filter(Boolean).map(v=>v.offline_state);return s.includes('update')?'update':s.includes('done')?'done':null;};
  function pill(cls,iconName,text,title){const x=n('span','cat-pill '+cls);x.innerHTML=pillSvg[iconName];if(text)x.append(text);if(title)x.title=title;return x;}
  // Ключ совпадает с путём модификации в каталоге. Пути на ПК и телефоне разные.
  let carKitModels = new Set();
  function hasCarKit(v) {
    return !!v && !v.is_pending && carKitModels.has([v.brand, v.name, v.modification].filter(Boolean).join('/'));
  }
  function carKitLabel(versions) {
    const total = versions.length;
    const count = versions.filter(hasCarKit).length;
    if (!count) return '';
    return count === total ? 'CarKit' : `CarKit · ${count}/${total}`;
  }
  function markVersion(row) {
    const badge = row.querySelector('.cat-carkit');
    if (hasCarKit(row._version)) {
      if (!badge) row.querySelector('strong').append(n('span', 'cat-carkit', 'CarKit'));
    } else if (badge) badge.remove();
  }
  function setCarKitModels(models) {
    carKitModels = new Set(Array.isArray(models) ? models : []);
    refreshPills(document);
    document.querySelectorAll('.model-version').forEach(markVersion);
  }
  function renderPills(b){const copy=b.querySelector('.cat-copy');if(!copy)return;const early=b._early,off=offlineOf(b._offline);const items=[];
    const carKit = carKitLabel(b._offline || []);
    if (carKit) items.push(n('span', 'cat-pill cat-carkit', carKit));
    if(early)items.push(pill('cat-pill-early'+(early.locked?' is-locked':''),early.locked?'lock':'star','ранний доступ'));
    if(off){const stale=off==='update',compact=early||carKit;items.push(pill('cat-pill-offline'+(stale?' is-stale':'')+(compact?' is-compact':''),stale?'update':'done',compact?'':(stale?'обновить':'офлайн'),stale?'Скачана заранее, на сервере новые файлы — обновить':'Скачана заранее — доступна без интернета'));}
    let row=copy.querySelector('.cat-pills');if(!items.length){if(row)row.remove();}else{if(!row){row=n('span','cat-pills');copy.querySelector('.cat-name').after(row);}row.replaceChildren(...items);}
    b.setAttribute('aria-label',`${b._label}. ${carKit ? carKit + '. ' : ''}${early?(early.locked?'Ранний доступ для подписчиков и тестировщиков. ':'Ранний доступ. '):''}${off==='done'?'Скачана заранее. ':off==='update'?'Скачана заранее, есть новые файлы. ':''}${b._meta||'Открыть'}`);}
  function refreshPills(root){(root||document).querySelectorAll('.cat-card').forEach(b=>{if(b._offline)renderPills(b);});}
  function card(item){const b=n('button','cat-card cat-'+(item.kind||'model'));b.type='button';const early=item.early;b._early=early||null;b._label=item.name;b._meta=item.meta;b._offline=item.kind==='brand'?null:(item.offline||null);(b._offline||[]).forEach(v=>window.OfflineUI?.track(v));b.append(image(item.image,'','cat-visual',item.kind==='brand'?{kind:'brand',brand:item.name}:null));const copy=n('span','cat-copy');copy.append(n('span','cat-name',item.name),n('span','cat-meta',item.meta||''));if(early){b.classList.add('cat-early');b.classList.toggle('is-locked',!!early.locked);}b.append(copy);renderPills(b);const foot=n('span','cat-foot');(item.colors||[]).filter(c=>statusNames[c]).forEach(c=>{const dot=n('i','cat-dot cat-dot-'+c);dot.title=statusNames[c];dot.setAttribute('aria-label',statusNames[c]);foot.append(dot)});if(item.kind!=='brand')foot.append(early?.locked?lockIcon():icon('chevron'));b.append(foot);b.addEventListener('click',item.onClick);return b;}
  function detail({brand,group,src,heroSrc,versions,onOpen,onLocked,selectedKey}){
    const choices=n('div','model-versions');choices.setAttribute('role','radiogroup');choices.setAttribute('aria-label','Модификация автомобиля');let chosen=versions.find(v=>v.key===selectedKey)||versions[0];
    const makeHero=()=>image(window.Catalog09?(chosen?.logo||src):src,group,'model-hero',{kind:'model',brand,model:group,modification:chosen?.modification||'',selectionKey:chosen?.key||'',heroSrc:chosen?.hero||heroSrc||''});
    const wrap=n('section','model-detail');let hero=makeHero();const title=n('h1','model-detail-title',`${brand} ${group}`.trim());const earlyTag=n('span','model-early-tag','★ ранний доступ');title.append(earlyTag);wrap.append(title,hero);
    const open=n('button','accent model-open');open.type='button';const actions=n('div','model-actions');const offline=n('button','model-offline');offline.type='button';offline.hidden=true;const apkcat=n('button','model-offline model-apkcat');apkcat.type='button';apkcat.hidden=true;actions.append(open,offline,apkcat);const syncOffline=()=>{if(window.OfflineUI){OfflineUI.bind(chosen,offline);OfflineUI.bindCatalog?.(apkcat);}};
    const syncEarly=()=>{const locked=!!chosen?.early_locked;wrap.classList.toggle('is-early-locked',locked);open.classList.toggle('accent',!locked);open.classList.toggle('model-open-early',locked);open.replaceChildren(...(locked?[lockIcon(),earlyOpenText()]:[icon('book'),n('span','','Открыть инструкцию'),icon('chevron')]));earlyTag.hidden=!(chosen?.early_open_at&&!locked);};
    versions.forEach(v=>{const row=n('label','model-version');const input=n('input');input.type='radio';input.name='model-version';input.value=v.key;input.checked=v===chosen;const text=n('span','');text.append(n('strong','',v.modification||'Основная версия'));if(statusNames[v.status_color])text.append(n('small','version-state '+v.status_color,statusNames[v.status_color]));if(v.submission_status_label)text.append(n('small','version-state submission-'+v.submission_status,v.submission_status_label));const preview=image(v.logo||src,'','version-visual');row.append(input,preview,text);row._version=v;markVersion(row);input.addEventListener('change',()=>{chosen=v;syncEarly();syncOffline();if(window.Catalog09?.transition){Catalog09.transition(hero,{kind:'model',brand,model:group,modification:v.modification||'',selectionKey:v.key,original:v.logo||src,heroSrc:v.hero||heroSrc||'',alt:group})}else{const next=makeHero();hero.replaceWith(next);hero=next}});choices.append(row)});
    syncEarly();wrap.append(choices);open.disabled=!chosen;open.addEventListener('click',()=>chosen?.early_locked?(onLocked||(()=>{}))(chosen):onOpen(chosen));wrap.append(actions);syncOffline();return wrap;
  }
  // Кнопка закрытой модели — в две строки: «Ранний доступ» и мельче «для подписчиков и тестировщиков» (одной строкой
  // на телефоне надпись рвалась на три неровные, 02.11.2026).
  function earlyOpenText(){const box=n('span','early-open-text');box.append(n('span','early-open-title','Ранний доступ'),n('small','early-open-who','для подписчиков и тестировщиков'));return box;}
  // Текст окна «Ранний доступ» — общий для ПК (boosty.js) и Android (app.js), окна у них свои. Владелец 02.11.2026: модели
  // сначала открыты не ради денег — способ ещё не проверен и может быть опасен; тестировщиком можно стать бесплатно
  // через Telegram (кнопка «Написать в Telegram» — в ряду ссылок окна).
  function earlyDate(seconds){const d=new Date(seconds*1000);const opts={day:'numeric',month:'long'};if(d.getFullYear()!==new Date().getFullYear())opts.year='numeric';return d.toLocaleDateString(window.i18n&&window.i18n.language()==='en'?'en-US':'ru-RU',opts);}
  function earlyAccessParagraphs(model){const body=n('p','early-body');body.append('Инструкция для ',n('b','',[model.brand,model.name,model.modification].filter(Boolean).join(' ')),` уже готова, но способ установки ещё не проверен полностью и потенциально опасен для магнитолы. Поэтому сначала её получают подписчики Boosty и тестировщики. Для всех она откроется ${earlyDate(model.early_open_at)}.`);return [body,n('p','early-tester','Стать тестировщиком можно бесплатно — напишите нам в Telegram.'),n('p','early-hint','Уже подписались? Войдите в аккаунт с той же почтой, что на Boosty, — модель откроется, когда подписка будет отмечена.')];}
  function summary(root){
    let box=root.querySelector('.selection-summary');if(!box){box=n('div','selection-summary');box.setAttribute('aria-live','polite');root.append(box)}
    const rows=[...root.querySelectorAll('.app-row,.app-choice')];const checked=rows.filter(r=>r.querySelector('input[type=checkbox]:checked'));const required=checked.filter(r=>r.querySelector('input:disabled')).length;
    box.replaceChildren(n('strong','','К установке'),n('span','',`Обязательные: ${required}`),n('span','',`Дополнительно: ${checked.length-required}`),n('b','',`Всего: ${checked.length}`));
  }
  function busy(root,label,items){
    let box=root.querySelector('.run-status');if(box)box.remove();box=n('section','run-status');box.setAttribute('role','status');box.append(n('h2','',label||'Выполняется установка'),n('p','run-event','Ожидаем ответ устройства…'));
    const progress=n('progress','run-progress');box.append(progress);
    if(items&&items.length){box.append(n('p','',`В очереди: ${items.length}`));const list=n('ul','run-queue');items.forEach(item=>{const row=n('li');row.dataset.path=item.path||'';row.dataset.state='pending';row.append(n('span','',item.name||String(item)),n('small','','Ожидает'));list.append(row)});box.append(list)}
    root.prepend(box);root.classList.add('is-running');return box;
  }
  const readerStyle='<style id="approved-reader">html,body{background:#171f25!important;color:#e9eff2!important;font-family:Segoe UI,Roboto,Arial,sans-serif!important;font-size:16px!important;line-height:1.65!important}body{box-sizing:border-box;max-width:920px;margin:0 auto!important;padding:20px!important}h1{font-size:26px!important;line-height:1.25!important}h2{font-size:21px!important;line-height:1.35!important}p,li{max-width:100%;overflow-wrap:anywhere}img,video{max-width:100%!important;height:auto!important}a{color:#9debd7!important}pre,code{white-space:pre-wrap;overflow-wrap:anywhere}table{max-width:100%}button,input,select{font:inherit}</style>';
  function reader(html){return /<\/head>/i.test(html)?html.replace(/<\/head>/i,readerStyle+'</head>'):readerStyle+html;}
  function progress(event){
    const root=document.querySelector('.is-running');if(!root||String(event.stage_index)!==root.dataset.stageIndex)return;
    const normalize=p=>String(p||'').split('\\').join('/').toLowerCase();
    const row=[...root.querySelectorAll('.run-queue li')].find(r=>normalize(r.dataset.path)===normalize(event.path));
    if(row){row.dataset.state=event.state;row.querySelector('small').textContent={running:'Установка…',done:'Готово',error:'Ошибка'}[event.state]||'Ожидает';}
    const bar=root.querySelector('progress');if(bar&&event.total>0){bar.max=event.total;bar.value=event.completed;}
    const title=root.querySelector('.run-status h2');if(title&&event.total>0)title.textContent=`Установка · ${event.completed} из ${event.total}`;
  }
  window.CatalogUI={card,detail,earlyAccessParagraphs,refreshPills,setCarKitModels};window.LabUI={n,icon,summary,busy,reader,progress};
})();
