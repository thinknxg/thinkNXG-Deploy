/* thinkNXG Deploy – shell behaviour (vanilla JS, no dependencies).
 * theme, sidebar, menus, tooltips, search palette, copy buttons, data tables.
 */
(() => {
	const root = document.documentElement;
	const $ = (s, c) => (c || document).querySelector(s);
	const $$ = (s, c) =>
		Array.prototype.slice.call((c || document).querySelectorAll(s));
	const store = {
		get: (k) => {
			try {
				return localStorage.getItem(k);
			} catch (e) {
				return null;
			}
		},
		set: (k, v) => {
			try {
				localStorage.setItem(k, v);
			} catch (e) {
				/* private mode */
			}
		},
	};

	/* ---------------------------------------------------------------- theme */
	function applyTheme(mode) {
		const dark =
			mode === 'dark' ||
			(mode === 'system' &&
				window.matchMedia('(prefers-color-scheme: dark)').matches);
		root.setAttribute('data-theme', dark ? 'dark' : 'light');
		$$('[data-theme-icon]').forEach((el) => {
			el.classList.toggle(
				'hide',
				el.getAttribute('data-theme-icon') !== (dark ? 'dark' : 'light'),
			);
		});
		$$('[data-theme-set]').forEach((b) => {
			b.classList.toggle('on', b.getAttribute('data-theme-set') === mode);
		});
	}
	let mode = store.get('tnx-theme') || 'system';
	applyTheme(mode);
	window
		.matchMedia('(prefers-color-scheme: dark)')
		.addEventListener('change', () => {
			if ((store.get('tnx-theme') || 'system') === 'system')
				applyTheme('system');
		});
	document.addEventListener('click', (e) => {
		const b = e.target.closest('[data-theme-set]');
		if (!b) return;
		mode = b.getAttribute('data-theme-set');
		store.set('tnx-theme', mode);
		applyTheme(mode);
	});

	/* -------------------------------------------------------------- sidebar */
	document.addEventListener('click', (e) => {
		if (e.target.closest('[data-sidebar-toggle]')) {
			const collapsed = root.getAttribute('data-sidebar') === 'collapsed';
			if (collapsed) root.removeAttribute('data-sidebar');
			else root.setAttribute('data-sidebar', 'collapsed');
			store.set('tnx-sidebar', collapsed ? 'open' : 'collapsed');
			const t = $('[data-sidebar-toggle]');
			if (t)
				t.setAttribute(
					'data-tip',
					collapsed ? 'Collapse sidebar' : 'Expand sidebar',
				);
		}
		if (e.target.closest('[data-nav-open]'))
			root.setAttribute('data-nav', 'open');
		if (e.target.closest('[data-nav-close]') || e.target.closest('.sb-link'))
			root.removeAttribute('data-nav');
	});

	/* ---------------------------------------------------- tooltips (collapsed) */
	const tip = $('#tnx-tip');
	function showTip(el) {
		const collapsed = root.getAttribute('data-sidebar') === 'collapsed';
		const inSidebar = !!el.closest('.sidebar');
		if (!tip || (inSidebar && !collapsed)) return;
		tip.textContent = el.getAttribute('data-tip');
		const r = el.getBoundingClientRect();
		if (inSidebar) {
			tip.style.left = `${r.right + 10}px`;
			tip.style.top = `${r.top + r.height / 2 - 14}px`;
		} else {
			tip.style.left = `${Math.max(8, r.left + r.width / 2 - 40)}px`;
			tip.style.top = `${r.bottom + 8}px`;
		}
		tip.classList.add('on');
	}
	document.addEventListener('mouseover', (e) => {
		const el = e.target.closest('[data-tip]');
		if (el) showTip(el);
	});
	document.addEventListener('mouseout', (e) => {
		if (e.target.closest('[data-tip]') && tip) tip.classList.remove('on');
	});
	document.addEventListener('focusin', (e) => {
		const el = e.target.closest('[data-tip]');
		if (el) showTip(el);
	});
	document.addEventListener('focusout', () => {
		if (tip) tip.classList.remove('on');
	});

	/* ---------------------------------------------------------------- menus */
	function closeMenus(except) {
		$$('.menu.open').forEach((m) => {
			if (m !== except) m.classList.remove('open');
		});
	}
	document.addEventListener('click', (e) => {
		const trigger = e.target.closest('[data-menu]');
		if (trigger) {
			const menu = document.getElementById(trigger.getAttribute('data-menu'));
			const open = menu.classList.contains('open');
			closeMenus();
			if (!open) menu.classList.add('open');
			return;
		}
		if (!e.target.closest('.menu')) closeMenus();
		else if (
			e.target.closest('.menu-item') &&
			!e.target.closest('[data-theme-set]')
		)
			closeMenus();
	});
	document.addEventListener('keydown', (e) => {
		if (e.key === 'Escape') {
			closeMenus();
			closePalette();
			$$('.drawer-back.open').forEach((d) => {
				d.classList.remove('open');
			});
		}
	});

	/* -------------------------------------------------------- search palette */
	const pal = $('#palette');
	const input = $('#palette-input');
	const list = $('#palette-list');
	let index = [];
	try {
		index = JSON.parse($('#search-index')?.textContent || '[]');
	} catch (e) {
		index = [];
	}
	let sel = 0;
	let shown = [];
	const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
	function esc(s) {
		return String(s).replace(/[&<>"]/g, (c) => ESC[c]);
	}
	function render() {
		const q = input.value.trim().toLowerCase();
		shown = index
			.filter(
				(i) => !q || `${i.label} ${i.hint}`.toLowerCase().indexOf(q) !== -1,
			)
			.slice(0, 12);
		if (sel >= shown.length) sel = 0;
		if (!shown.length) {
			list.innerHTML = '<li class="empty-line">No results</li>';
			return;
		}
		list.innerHTML = shown
			.map(
				(i, n) =>
					`<li class="${n === sel ? 'sel' : ''}"><a href="${esc(i.url)}"><span>${esc(i.label)}</span><small>${esc(i.hint)}</small></a></li>`,
			)
			.join('');
	}
	function openPalette() {
		if (!pal) return;
		pal.classList.add('open');
		input.value = '';
		sel = 0;
		render();
		setTimeout(() => {
			input.focus();
		}, 0);
	}
	function closePalette() {
		if (pal) pal.classList.remove('open');
	}
	if (pal) {
		input.addEventListener('input', () => {
			sel = 0;
			render();
		});
		input.addEventListener('keydown', (e) => {
			if (e.key === 'ArrowDown') {
				sel = Math.min(sel + 1, shown.length - 1);
				render();
				e.preventDefault();
			} else if (e.key === 'ArrowUp') {
				sel = Math.max(sel - 1, 0);
				render();
				e.preventDefault();
			} else if (e.key === 'Enter' && shown[sel]) {
				window.location.href = shown[sel].url;
			}
		});
		pal.addEventListener('click', (e) => {
			if (e.target === pal) closePalette();
		});
	}
	document.addEventListener('click', (e) => {
		if (e.target.closest('[data-palette-open]')) openPalette();
	});
	document.addEventListener('keydown', (e) => {
		if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
			e.preventDefault();
			openPalette();
		} else if (
			e.key === '/' &&
			!/input|textarea|select/i.test(document.activeElement?.tagName || '')
		) {
			e.preventDefault();
			openPalette();
		}
	});

	/* ---------------------------------------------------------- copy buttons */
	document.addEventListener('click', (e) => {
		const b = e.target.closest('[data-copy]');
		if (!b) return;
		let text = b.getAttribute('data-copy');
		if (text.charAt(0) === '#') {
			const el = $(text);
			text = el ? (el.value || el.textContent).trim() : '';
		}
		const done = () => {
			const old = b.innerHTML;
			b.textContent = 'Copied';
			setTimeout(() => {
				b.innerHTML = old;
			}, 1400);
		};
		if (navigator.clipboard && window.isSecureContext)
			navigator.clipboard.writeText(text).then(done);
		else {
			const ta = document.createElement('textarea');
			ta.value = text;
			document.body.appendChild(ta);
			ta.select();
			try {
				document.execCommand('copy');
				done();
			} catch (err) {
				/* ignore */
			}
			ta.remove();
		}
	});

	/* ------------------------------------------------------------ drawers */
	document.addEventListener('click', (e) => {
		const open = e.target.closest('[data-drawer-open]');
		if (open) {
			const d = document.getElementById(open.getAttribute('data-drawer-open'));
			if (d) d.classList.add('open');
		}
		if (
			e.target.closest('[data-drawer-close]') ||
			e.target.classList?.contains('drawer-back')
		) {
			$$('.drawer-back.open').forEach((d) => {
				d.classList.remove('open');
			});
		}
	});

	/* ----------------------------------------------------------- data tables
	 * <div data-table data-page-size="10"> with an optional [data-filter] input,
	 * [data-filter-select="col-index"] selects, sortable <th data-sort>, and a
	 * [data-count] / [data-pager] footer. Works on the rows already in the DOM. */
	function DataTable(el) {
		const tbody = $('tbody', el);
		if (!tbody) return;
		const rows = $$('tr', tbody).filter(
			(r) => !r.hasAttribute('data-empty-row'),
		);
		const size = Number.parseInt(el.getAttribute('data-page-size') || '10', 10);
		let page = 1;
		let sortCol = -1;
		let sortDir = 1;
		let q = '';
		const selects = {};
		function cellText(r, i) {
			const c = r.children[i];
			return c ? (c.getAttribute('data-v') || c.textContent).trim() : '';
		}
		function matches(r) {
			if (q && r.textContent.toLowerCase().indexOf(q) === -1) return false;
			for (const col in selects) {
				if (selects[col] && cellText(r, +col).toLowerCase() !== selects[col])
					return false;
			}
			return true;
		}
		function update() {
			const vis = rows.filter(matches);
			if (sortCol >= 0) {
				vis.sort((a, b) => {
					const x = cellText(a, sortCol);
					const y = cellText(b, sortCol);
					const nx = Number.parseFloat(x);
					const ny = Number.parseFloat(y);
					const r =
						!Number.isNaN(nx) && !Number.isNaN(ny) && /^[\d.\-]/.test(x)
							? nx - ny
							: x.localeCompare(y, undefined, { numeric: true });
					return r * sortDir;
				});
				vis.forEach((r) => {
					tbody.appendChild(r);
				});
			}
			const pages = Math.max(1, Math.ceil(vis.length / size));
			if (page > pages) page = pages;
			rows.forEach((r) => {
				r.style.display = 'none';
			});
			vis.slice((page - 1) * size, page * size).forEach((r) => {
				r.style.display = '';
			});
			const empty = $('[data-empty-row]', tbody);
			if (empty) empty.style.display = vis.length ? 'none' : '';
			const count = $('[data-count]', el);
			if (count)
				count.textContent = vis.length
					? `Showing ${(page - 1) * size + 1}–${Math.min(page * size, vis.length)} of ${vis.length}`
					: '0 results';
			const pager = $('[data-pager]', el);
			if (pager) {
				pager.innerHTML = `<button class="btn sm" data-p="-1"${page <= 1 ? ' disabled' : ''}>Previous</button><span>${page} / ${pages}</span><button class="btn sm" data-p="1"${page >= pages ? ' disabled' : ''}>Next</button>`;
			}
		}
		const f = $('[data-filter]', el);
		if (f)
			f.addEventListener('input', () => {
				q = f.value.trim().toLowerCase();
				page = 1;
				update();
			});
		$$('[data-filter-select]', el).forEach((s) => {
			s.addEventListener('change', () => {
				selects[s.getAttribute('data-filter-select')] = s.value.toLowerCase();
				page = 1;
				update();
			});
		});
		$$('th[data-sort]', el).forEach((th) => {
			th.setAttribute('tabindex', '0');
			const go = () => {
				const i = Array.prototype.indexOf.call(th.parentNode.children, th);
				sortDir = sortCol === i ? -sortDir : 1;
				sortCol = i;
				$$('th', el).forEach((o) => {
					o.removeAttribute('aria-sort');
				});
				th.setAttribute(
					'aria-sort',
					sortDir === 1 ? 'ascending' : 'descending',
				);
				update();
			};
			th.addEventListener('click', go);
			th.addEventListener('keydown', (e) => {
				if (e.key === 'Enter') go();
			});
		});
		el.addEventListener('click', (e) => {
			const p = e.target.closest('[data-p]');
			if (p) {
				page += Number.parseInt(p.getAttribute('data-p'), 10);
				update();
			}
		});
		const initial = el.getAttribute('data-initial-filter');
		if (f && initial) {
			f.value = initial;
			q = initial.toLowerCase();
		}
		update();
	}
	$$('[data-table]').forEach(DataTable);

	/* -------------------------------------------------- view toggle (table/cards) */
	document.addEventListener('click', (e) => {
		const b = e.target.closest('[data-view]');
		if (!b) return;
		const scope = b.closest('[data-views]');
		if (!scope) return;
		const v = b.getAttribute('data-view');
		$$('[data-view]', scope).forEach((x) => {
			x.classList.toggle('on', x === b);
		});
		$$('[data-view-pane]', scope).forEach((p) => {
			p.classList.toggle('hide', p.getAttribute('data-view-pane') !== v);
		});
		store.set(`tnx-view-${scope.getAttribute('data-views') || 'x'}`, v);
	});
	$$('[data-views]').forEach((scope) => {
		const v = store.get(`tnx-view-${scope.getAttribute('data-views') || 'x'}`);
		const b = v && $(`[data-view="${v}"]`, scope);
		if (b) b.click();
	});

	/* -------------------------------------------------------- relative time */
	window.tnxAgo = (iso) => {
		const d = new Date(String(iso).replace(' ', 'T'));
		if (Number.isNaN(d)) return '';
		const s = Math.max(0, (Date.now() - d.getTime()) / 1000);
		if (s < 60) return 'just now';
		if (s < 3600) return `${Math.floor(s / 60)} min ago`;
		if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
		return `${Math.floor(s / 86400)} d ago`;
	};
})();
