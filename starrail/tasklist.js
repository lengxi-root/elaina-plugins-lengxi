function renderTaskList(host, catalog, tasks, change) {
    // 由面板内联，多个配置编辑器共享样式，事件只绑定到各自的控件。
    if (!document.getElementById('sra-tasklist-style')) {
        const style = document.createElement('style');
        style.id = 'sra-tasklist-style';
        style.textContent = `
.sra-tasklist {display:grid;gap:12px;min-width:0;container:sra-tasklist / inline-size;color:#1a1a2e}
.sra-tasklist .sra-job {min-width:0;background:#f8f9fa;border:1px solid #e6e7ed;border-radius:12px;padding:13px}
.sra-tasklist .sra-bar {display:flex;align-items:center;flex-wrap:wrap;gap:7px;margin-bottom:12px}
.sra-tasklist .sra-num {display:grid;place-items:center;background:#e9ebfc;color:#4752c4;font-size:13px;font-weight:650;min-width:28px;height:28px;border-radius:8px}
.sra-tasklist .sra-cost {font-size:12px;color:#4a4a6a}
.sra-tasklist .sra-tools {display:flex;gap:4px;margin-left:auto}
.sra-tasklist button {background:white;border:1px solid #e1e3ea;border-radius:8px;min-height:32px;font-size:13px;padding:4px 10px;color:#4a4a6a;cursor:pointer}
.sra-tasklist button:disabled {opacity:.45;cursor:default}
.sra-tasklist button:hover:not(:disabled) {background:#f0f2ff;color:#4752c4;border-color:#c6cbff}
.sra-tasklist .sra-remove {color:#c93d50}
.sra-tasklist .sra-remove:hover:not(:disabled) {background:#fff1f2;color:#c93d50;border-color:#f5bfc7}
.sra-tasklist .sra-fields {display:grid;gap:10px;grid-template-columns:minmax(0,1fr) minmax(0,1.7fr) 74px 74px auto;align-items:end}
.sra-tasklist label {display:grid;min-width:0;gap:5px;color:#4a4a6a;font-size:12px}
.sra-tasklist select,.sra-tasklist input[type=number] {width:100%;min-width:0;box-sizing:border-box;color:#1a1a2e;font:inherit;font-size:13px;background:#fff;border:1px solid #dfe1ea;border-radius:8px;min-height:36px;padding:5px 7px;text-overflow:ellipsis}
.sra-tasklist select:disabled,.sra-tasklist input:disabled {background:#eff1f4;color:#777893;cursor:default}
.sra-tasklist input:invalid {border-color:#d94f62}
.sra-tasklist .sra-auto {display:flex;align-items:center;min-height:36px;font-size:13px;white-space:nowrap;cursor:pointer}
.sra-tasklist input[type=checkbox] {width:16px;height:16px;margin:0 2px;accent-color:#5865f2}
.sra-tasklist .sra-foot {display:flex;align-items:center;flex-wrap:wrap;gap:8px 12px;color:#666782;font-size:12px}
.sra-tasklist .sra-add {color:#4752c4;background:#eff1ff;border-color:#e6e8ff;min-height:36px;padding:6px 13px}
@container sra-tasklist (max-width:760px) {
    .sra-tasklist .sra-fields {grid-template-columns:repeat(6,minmax(0,1fr))}
    .sra-tasklist .sra-fields label {grid-column:span 2}
    .sra-tasklist .sra-fields label:nth-child(2) {grid-column:span 4}
}
@container sra-tasklist (max-width:460px) {
    .sra-tasklist .sra-fields label:nth-child(-n+2) {grid-column:1 / -1}
    .sra-tasklist .sra-fields {gap:8px}
    .sra-tasklist .sra-job {padding:10px}
    .sra-tasklist .sra-tools button {min-height:34px;padding:4px 8px}
}
@container sra-tasklist (max-width:300px) {
    .sra-tasklist .sra-fields label:nth-child(n+3) {grid-column:span 3}
    .sra-tasklist .sra-fields label:last-child {grid-column:1 / -1}
    .sra-tasklist .sra-cost {order:3;width:100%}
}`;
        document.head.append(style);
    }

    const kinds = new Map(Object.entries(catalog).filter(([, item]) => Array.isArray(item?.levels) && item.levels.length));
    function element(tag, cls, text) {
        const el = document.createElement(tag);
        if (cls) el.className = cls;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    function button(label, action, disabled = false, cls = '') {
        const el = element('button', cls, label);
        el.type = 'button';
        el.disabled = disabled;
        el.addEventListener('click', action);
        return el;
    }

    function select(entries, value, fallback, update) {
        const el = element('select');
        const known = entries.some(([id]) => String(id) === String(value));
        if (!known) {
            const missing = new Option(fallback, '', true, true);
            missing.disabled = true;
            el.add(missing);
        }
        for (const [id, name] of entries) el.add(new Option(name, String(id)));
        if (known) el.value = String(value);
        el.disabled = !entries.length;
        el.title = el.selectedOptions[0]?.textContent || '';
        el.addEventListener('change', () => update(el.value));
        return el;
    }

    function maximum(kind) {
        return Number.isInteger(kind.max_count) && kind.max_count > 0 ? kind.max_count : 1;
    }

    function dungeon(id, count) {
        const kind = kinds.get(id);
        const level = kind.levels[0];
        return {
            id, name: kind.name, level: level.id, levelName: level.name,
            count: Number.isInteger(count) ? Math.max(1, Math.min(count, maximum(kind))) : 1,
        };
    }

    function redraw() {
        render();
        change();
    }

    function move(index, step) {
        const [task] = tasks.splice(index, 1);
        tasks.splice(index + step, 0, task);
        redraw();
    }

    function taskRow(task, index) {
        const kind = kinds.get(task.id);
        const row = element('div', 'sra-job');
        const bar = element('div', 'sra-bar');
        const tools = element('div', 'sra-tools');
        tools.append(
            button('上移', () => move(index, -1), index === 0),
            button('下移', () => move(index, 1), index === tasks.length - 1),
            button('删除', () => { tasks.splice(index, 1); redraw(); }, false, 'sra-remove'),
        );
        const cost = kind?.cost != null ? '每次 ' + kind.cost + ' 开拓力' : '请选择副本';
        bar.append(element('span', 'sra-num', index + 1), element('span', 'sra-cost', cost), tools);
        const fields = element('div', 'sra-fields');
        row.append(bar, fields);

        function field(title, input) {
            const label = element('label', '', title);
            label.append(input);
            fields.append(label);
        }

        // 只替换被编辑的一项，旧配置的额外字段和未修改的任务保持原样。
        function edit(values, refresh = true) {
            tasks[index] = { ...tasks[index], ...values };
            if (refresh) render();
            change();
        }

        const types = Array.from(kinds, ([id, item]) => [id, item.name]);
        field('副本类型', select(types, task.id, task.name || '请选择副本', id => {
            if (kinds.has(id)) edit(dungeon(id, tasks[index].count));
        }));
        const levels = (kind?.levels || []).map(level => {
            const result = Array.isArray(level.result) ? level.result.join('、') : level.result;
            return [level.id, result ? level.name + ' · ' + result : level.name];
        });
        field('关卡与掉落', select(levels, task.level, task.levelName || '请选择关卡', value => {
            const level = kind?.levels.find(item => String(item.id) === value);
            if (level) edit({ level: level.id, levelName: level.name });
        }));

        function number(key, title, max) {
            const input = element('input');
            input.type = 'number';
            input.min = '1';
            input.max = String(max);
            input.step = '1';
            input.disabled = !!task.autoDetect;
            input.inputMode = 'numeric';
            input.title = title + '（1–' + max + '）';
            // 旧配置用 0 表示未指定轮数。只有实际填写时才转换为 1–99。
            if (key === 'runtimes' && task[key] === 0) {
                input.placeholder = '旧值 0';
            } else {
                input.value = String(task[key] ?? 1);
            }
            function commit(value) {
                if (value !== tasks[index][key]) edit({ [key]: value }, false);
            }
            input.addEventListener('input', () => {
                if (!input.disabled && input.validity.valid && Number.isInteger(input.valueAsNumber)) commit(input.valueAsNumber);
            });
            input.addEventListener('change', () => {
                if (input.disabled) return;
                const entered = input.valueAsNumber;
                if (!Number.isFinite(entered) && key === 'runtimes' && tasks[index][key] === 0) return;
                const value = Math.min(max, Math.max(1, Math.trunc(Number.isFinite(entered) ? entered : tasks[index][key]) || 1));
                input.value = String(value);
                commit(value);
            });
            field(title, input);
        }
        number('count', '次数', kind ? maximum(kind) : 99);
        number('runtimes', '轮数', 99);
        const auto = element('label', 'sra-auto');
        const box = element('input');
        box.type = 'checkbox';
        box.checked = !!task.autoDetect;
        box.addEventListener('change', () => edit({ autoDetect: box.checked }));
        auto.append(box, '自动分配');
        fields.append(auto);
        return row;
    }

    function render() {
        const footer = element('div', 'sra-foot');
        const add = button('＋ 添加副本', () => {
            const id = kinds.keys().next().value;
            tasks.push({ ...dungeon(id, 1), runtimes: 1, autoDetect: false });
            redraw();
        }, !kinds.size, 'sra-add');
        footer.append(add, element('span', '', kinds.size ? '按列表顺序挑战，自动分配时由助手决定次数和轮数。' : '未加载副本目录。'));
        host.replaceChildren(...tasks.map(taskRow), footer);
    }

    host.classList.add('sra-tasklist');
    render();
}
