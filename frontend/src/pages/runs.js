import {heading, panel} from '../components/common/heading.js';
import {records} from '../components/common/records.js';
import {badge} from '../components/common/status.js';
import {statusLabels} from '../constants/workflow.js';
import {topic} from '../constants/project.js';
import {date, esc} from '../utils/dom.js';

function quotaPanel(quota) {
  if (!quota) return '';
  if (quota.managed===false) return panel('试算额度', '<p class="empty">该执行早于额度登记，不经额度调度。</p>');
  const note = !quota.quota_ready && quota.status==='queued' ? '<p class="note">额度未拿齐，暂不开跑。</p>' : '';
  const demand = quota.demand.length
    ? records(['窑口库','占用字节'], quota.demand.map(x=>[esc(x.node_id), x.bytes]))
    : '<p class="empty">本执行不占用窑口库额度。</p>';
  const loans = quota.loans.length
    ? records(['借自窑口库','需求库','借额字节','状态'], quota.loans.map(x=>[esc(x.lender_node), esc(x.borrower_node), x.bytes, x.returned_at?'已归还':'借用中']))
    : '';
  const waiting = quota.waiting.length
    ? records(['等待窑口库','缺口字节','原因'], quota.waiting.map(x=>[esc(x.node_id), x.short_bytes, esc(x.reason)]))
    : '';
  return panel('试算额度', `${note}${demand}${loans}${waiting}`);
}

export function runsPage(state, identity) {
  const selected = state.runs.find(row=>row.id===identity) || state.runs[0];
  const cases = new Map(state.cases.map(row=>[row.id, row.title]));
  const rows = state.runs.map(row=>[`<a href="#runs/${row.id}">${esc(cases.get(row.case_id) || row.case_id)}</a>`, badge(row.status), esc(row.owner), esc(date(row.created_at))]);
  const result = state.evidence.find(row=>row.run_id===selected?.id);
  const active = selected && ['queued','running'].includes(selected.status);
  const quota = selected && state.quota?.run_id===selected.id ? state.quota : null;
  const detail = selected ? `<h2>${esc(cases.get(selected.case_id) || selected.case_id)}</h2>
    <p data-testid="run-status">${badge(selected.status)}</p>
    <dl><dt>启动时间</dt><dd>${esc(date(selected.started_at))}</dd><dt>完成时间</dt><dd>${esc(date(selected.finished_at))}</dd></dl>
    ${selected.error ? `<p class="error">${esc(selected.error)}</p>` : ''}
    ${active?'<p class="note">后台处理中，记录会自动刷新。</p>':''}
    ${result?`<a class="button" href="#evidence/${result.id}">查看业务证据</a>`:''}
    ${quotaPanel(quota)}` : '<h2>执行记录</h2><p>从档案创建一条执行记录后，可在此查看进度。</p>';
  const audit = state.audit.filter(x=>selected && x.reference===String(selected.id) && ['enqueue', 'complete', 'failed'].includes(x.action));
  return `${heading(topic.modules[2], `${state.spec.entity_labels[1]}与后台处理进度`, '<button class="secondary" type="button" id="refresh">刷新记录</button>')}
    <div class="spread"><section>${records(['档案','状态','经办','提交时间'], rows, '暂无执行记录。')}</section><aside class="brief">${detail}</aside></div>
    ${audit.length?panel('操作记录', records(['操作者','操作','时间'], audit.map(x=>[esc(x.actor),esc(statusLabels[x.action]||'提交执行'),esc(date(x.created_at))]))):''}`;
}
