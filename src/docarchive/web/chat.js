// AI와 대화 tab: one message at a time; the program does what the AI read. Saving a rule and moving documents
// wait for the user's [이 기준 저장] / [옮기기]. The saved rules are listed in the 분류·정리 tab (분류 기준).
(() => {
  const {api, el, toast, $, button, openDoc, showTab} = window.DA;
  const log = $('#chat-log');
  let shown = [];   // documents the last answer listed: "2번" refers to these
  let prev = '';    // the user's last message: "가팀 쪽 말이야" corrects it
  let busy = false;
  const INTRO = '문서 찾기, 문서 내용 묻기(문서를 읽고 답함), 요약, 문서 옮기기, 잘못 들어간 문서 빼기를 말로 할 수 있습니다.\n' +
    '옮기기와 빼기는 제가 묻고, 버튼을 눌러야 실행됩니다. 아래 예시를 눌러 보세요.';
  const LABEL = {guide: '이 기준 저장', move: '옮기기', unfile: '빼고 다시 분류'};

  function say(who, text) {
    const m = el('div', {className: 'msg ' + who}, el('div', {className: 'txt', textContent: text}));
    log.append(m);
    m.scrollIntoView({block: 'end', behavior: 'smooth'});
    return m;
  }

  function docList(m, docs) {
    const ol = el('ol', {className: 'cdocs'});
    for (const d of docs) {
      const li = el('li', {},
        el('div', {className: 'nm', textContent: d.name + (d.missing ? ' (원본 없음)' : '')}),
        el('div', {className: 'where', textContent: d.where}));
      const about = d.summary || '';
      if (about) li.append(el('div', {className: 'about', textContent: about}));
      li.append(el('div', {className: 'btns'},
        button('원본 열기', () => openDoc(d.doc_id, 'source'), 'sm'),
        button('노트 열기', () => openDoc(d.doc_id, 'note'), 'sm')));
      ol.append(li);
    }
    m.append(ol);
  }

  function undoButton(m, batch) {
    const row = el('div', {className: 'prop'});
    const b = button('되돌리기', async () => {
      b.disabled = true;
      try {
        const r = await api(`/api/organize/batches/${encodeURIComponent(batch)}/undo`, {method: 'POST'});
        if (r.back) row.replaceChildren(el('span', {className: 'info', textContent: '되돌림'}));
        else b.disabled = false;  // nothing went back (in use, or filed again since): the button stays
        say('ai', r.back ? `되돌렸습니다(${r.back}개)` + (r.skipped ? `. ${r.skipped}개는 건너뛰었습니다.` : '.')
          : '되돌리지 못했습니다. 그 뒤에 다시 분류됐거나 파일이 사용 중입니다.');
      } catch (e) { b.disabled = false; toast(e.message); }
    }, 'sm');
    row.append(b);
    m.append(row);
  }

  function proposal(m, prop) {
    const row = el('div', {className: 'prop'});
    const apply = button(LABEL[prop.kind] || '적용', async () => {
      apply.disabled = cancel.disabled = true;
      try {
        const r = await api('/api/chat/apply', {method: 'POST', body: JSON.stringify({proposal: prop})});
        const none = prop.kind !== 'guide' && !r.moved;
        if (none && r.failed) { apply.disabled = cancel.disabled = false; }  // in use: try again after closing it
        else row.replaceChildren(el('span', {className: 'info',
          textContent: none ? (prop.kind === 'unfile' ? '빼지 못함' : '옮기지 못함') : '적용함'}));
        const a = say('ai', r.reply);
        if (r.batch) undoButton(a, r.batch);
      } catch (e) { apply.disabled = cancel.disabled = false; toast(e.message); }
    }, 'p sm');
    const cancel = button('취소', () => row.replaceChildren(el('span', {className: 'info', textContent: '취소함'})), 'sm');
    row.append(apply, cancel);
    m.append(row);
  }

  async function send(text) {
    if (busy) return;
    busy = true;
    $('#chat-send').disabled = true;
    say('me', text);
    const wait = say('ai wait', 'AI가 읽는 중… (PC에 따라 수십 초 걸릴 수 있음)');
    try {
      const r = await api('/api/chat', {method: 'POST', body: JSON.stringify({message: text, shown, prev})});
      prev = text;
      wait.remove();
      const m = say('ai', r.reply);
      if (r.docs && r.docs.length) { docList(m, r.docs); shown = r.docs.map(d => d.doc_id); }
      if (r.proposal) proposal(m, r.proposal);
    } catch (e) {
      wait.classList.remove('wait');
      wait.querySelector('.txt').textContent = '오류: ' + e.message;
    } finally {
      busy = false;
      $('#chat-send').disabled = false;
      $('#chat-q').focus();
    }
  }

  $('#chat-f').onsubmit = e => {
    e.preventDefault();
    const t = $('#chat-q').value.trim();
    if (!t) return;
    $('#chat-q').value = '';
    send(t);
  };
  $('#chat-guides').onclick = e => { e.preventDefault(); history.replaceState(null, '', '#organize'); showTab('organize'); };
  window.loadChat = async () => {
    $('#chat-q').focus();
    if (log.children.length) return;
    let examples = [];
    try { examples = (await api('/api/guidance')).examples || []; } catch (e) { /* the intro works without examples */ }
    const m = say('ai', INTRO);
    if (examples.length) {  // a click puts the sentence in the box (sent with 보내기, so it can be changed first)
      m.append(el('div', {className: 'egs'}, ...examples.map(x => button(x, () => { const q = $('#chat-q'); q.value = x; q.focus(); }))));
    }
  };
})();
