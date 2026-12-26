// 분류·정리 tab: 분류 대기 / 분류 기준 (what the user told the AI) / 분류 기록 (undo)
(() => {
  const {api, el, toast, $, button, table} = window.DA;
  const box = $('#org');
  const h = (t) => el('h2', {textContent: t});
  const p = (t, cls) => el('p', {textContent: t, className: cls || 'info'});
  const panel = (...kids) => el('div', {className: 'box'}, ...kids);

  async function load() {
    box.replaceChildren(p('불러오는 중…'));
    try {
      const s = await api('/api/organize/summary');
      box.replaceChildren(intro(s), await sectionPending(), await sectionGuides(), await sectionBatches());
    } catch (e) { box.replaceChildren(p('오류: ' + e.message)); }
  }
  window.loadOrganize = load;

  function intro(s) {
    if (!s.enabled) return p('자동 분류가 꺼져 있습니다. 입력 폴더의 새 문서는 문서함의 _신규 폴더로 들어갑니다.');
    const t = s.llm
      ? 'AI가 문서를 읽고 Obsidian 노트를 주제 폴더에 정리합니다. 틀리면 Obsidian에서 노트를 맞는 폴더로 옮기세요(입력 폴더로 들어온 원본도 함께 옮겨집니다).'
      : 'AI가 꺼져 있어 새 문서는 분류 대기에서 기다립니다(검색은 됩니다). AI를 켜면 읽고 분류합니다.';
    return p(t);
  }

  // ------------------------------------------------------------------ 분류 대기
  async function sectionPending() {
    const d = await api('/api/organize/pending');
    const wrap = el('div', {}, h('분류 대기' + (d.items.length ? ` ${d.items.length}건` : '')));
    if (!d.items.length) { wrap.append(panel(el('div', {className: 'empty', textContent: '없음. 넣을 폴더가 아직 없는 입력 문서가 여기서 기다립니다.'}))); return wrap; }
    const dl = el('datalist', {id: 'org-folders'}); d.folders.forEach(f => dl.append(el('option', {value: f})));
    const all = button('전부 다시 판단', async e => {
      e.target.disabled = true; e.target.textContent = '판단 중…';
      try {
        const r = await api('/api/organize/pending/rejudge', {method: 'POST', body: '{}'});
        toast(r.ai_failed ? 'AI가 응답하지 않아 멈췄습니다. AI가 켜져 있는지 확인하세요'
          : `옮김 ${r.moved}건` + (r.still ? ` · 여전히 대기 ${r.still}건` : '') + (r.gone ? ` · 이미 없어진 ${r.gone}건 정리` : ''));
      } catch (err) { toast(err.message); }
      load();
    });
    const t = el('table');
    t.append(el('tr', {}, el('th', {textContent: '문서'}), el('th', {textContent: '이유'}), el('th', {textContent: '넣을 폴더'}), el('th')));
    for (const it of d.items) {
      const inp = el('input', {value: it.suggestion || '', placeholder: '폴더를 고르거나 새 이름', size: 24});
      inp.setAttribute('list', 'org-folders');
      const go = button('이 폴더로', async () => {
        if (!inp.value.trim()) return toast('넣을 폴더를 적거나 고르세요');
        try { const r = await api(`/api/organize/pending/${it.id}`, {method: 'POST', body: JSON.stringify({folder: inp.value.trim()})}); toast('옮겼습니다: ' + r.folder); load(); }
        catch (e) { toast(e.message); }
      }, 'p sm');
      // 확신 means something only when the AI picked a folder (one that exists, not sure enough to move by itself)
      const sure = it.suggestion && it.confidence > 0 ? `확신 ${Math.round(it.confidence * 100)}%` : '';
      const why = [it.reason, sure].filter(Boolean).join(' · ');
      const name = it.folder ? `${it.name} (폴더 · 파일 ${it.files}개)` : it.name;
      t.append(el('tr', {}, el('td', {className: 'nm', textContent: name}), el('td', {className: 'nm', textContent: why}),
        el('td', {}, inp), el('td', {className: 'act'}, go)));
    }
    wrap.append(panel(el('p', {className: 'row2'}, all, el('span', {className: 'info', textContent: '분류 대기 문서도 이미 보관돼 있어 검색됩니다. 폴더나 분류 기준이 바뀌면 AI가 알아서 다시 판단합니다.'})), dl, t,
      p('직접 고른 폴더는 다음 판단의 예시로 쓰입니다.')));
    return wrap;
  }

  // ------------------------------------------------------------------ 분류 기준 (guidance for the AI)
  async function sectionGuides() {
    const wrap = el('div', {id: 'guides-sec'}, h('분류 기준'));
    const list = el('div');
    const inp = el('input', {placeholder: '예: 앞으로 회의록은 회의 폴더에 넣어줘', size: 40});
    inp.style.flex = '1';
    const add = button('추가', async () => {
      const text = inp.value.trim();
      if (!text) return toast('기준을 적어 주세요');
      try { await api('/api/guidance', {method: 'POST', body: JSON.stringify({text})}); inp.value = ''; toast('저장했습니다. 분류 대기 문서를 곧 다시 판단합니다'); drawGuides(list); }
      catch (e) { toast(e.message); }
    }, 'p');
    inp.onkeydown = e => { if (e.key === 'Enter') add.onclick(); };
    await drawGuides(list);
    wrap.append(panel(p('AI가 문서를 분류하고 묶을 때 따릅니다. AI와 대화 탭에서 말로 줘도 됩니다. 추가하거나 지우면 분류 대기 문서를 다시 판단합니다. 이미 분류된 문서는 그대로 두니, 옮기려면 대화 탭에서 "…를 … 폴더로 옮겨줘"라고 말하세요.'),
      list, el('p', {className: 'row2'}, inp, add)));
    return wrap;
  }
  async function drawGuides(list) {
    try {
      const d = await api('/api/guidance');
      list.replaceChildren();
      if (!d.items.length) { list.append(el('div', {className: 'empty', textContent: '아직 없습니다.'})); return; }
      for (const g of d.items) {
        list.append(el('div', {className: 'grow'},
          el('span', {className: 'gt', textContent: g.text}),
          el('span', {className: 'info', textContent: (g.ts || '').slice(0, 10)}),
          button('지우기', async () => {
            if (!confirm(`이 기준을 지울까요?\n"${g.text}"`)) return;
            try { await api(`/api/guidance/${g.id}/delete`, {method: 'POST'}); toast('지웠습니다. 분류 대기 문서를 다시 판단합니다'); drawGuides(list); }
            catch (e) { toast(e.message); }
          }, 'sm')));
      }
    } catch (e) { list.replaceChildren(p('오류: ' + e.message)); }
  }

  // ------------------------------------------------------------------ 분류 기록
  function docsOf(b) {
    if (!b.names || !b.names.length) return `${b.done + (b.undone || 0)}개`;
    const total = b.n || b.names.length;
    return b.names.slice(0, 3).join(', ') + (total > 3 ? ` 외 ${total - 3}개` : '');
  }
  async function sectionBatches() {
    const rows = await api('/api/organize/batches');
    const wrap = el('details', {}, el('summary', {textContent: `분류 기록(되돌리기)${rows.length ? ` ${rows.length}건` : ''}`}));
    if (!rows.length) { wrap.append(panel(el('div', {className: 'empty', textContent: '없음'}))); return wrap; }
    wrap.append(panel(table(['시각', '무엇으로', '문서', '넣은 폴더', ''], rows.map(b => [(b.ts || '').slice(0, 16).replace('T', ' '), b.kind, docsOf(b),
      (b.folders || []).join(', '),
      b.undoable ? button('되돌리기', async () => {
        if (!confirm(`이 기록의 문서 ${b.done}개를 전에 있던 분류로 되돌릴까요? (입력 폴더로 들어온 원본은 원래 폴더로 돌아갑니다)`)) return;
        try { const r = await api(`/api/organize/batches/${encodeURIComponent(b.batch_id)}/undo` + (b.last_id ? `?upto=${b.last_id}` : ''), {method: 'POST'}); toast(`되돌림 ${r.back} · 건너뜀 ${r.skipped}`); load(); }
        catch (e) { toast(e.message); }
      }, 'sm') : (b.undone ? '되돌림' : '')]))));
    return wrap;
  }
})();
