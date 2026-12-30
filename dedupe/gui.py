import os, time, queue, threading, tkinter as tk
from tkinter import ttk, filedialog, messagebox
from .core import (scan, find_duplicates, default_actions, reset_group_actions,
                   build_plan, plan_to_html, plan_to_csv, plan_to_xlsx,
                   execute_plan, choose_keep, HashCache,
                   human_size, save_session, load_session, reconcile, import_plan)

EXCLUDE = [".dedupe_quarantine", "dedupe_cache.json", "dedupe_session.json"]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Dedupe — dry-run first")
        self.geometry("1240x780")
        self.groups, self.actions, self.dests = [], {}, {}
        self.item_map = {}
        self.q = queue.Queue()
        self.root_dir = tk.StringVar()
        self.policy = tk.StringVar(value="oldest")
        self.status = tk.StringVar(value="Готово")
        self._cur_phase = None
        self._t0 = 0.0
        self.known = set()          # все пути с последнего скана
        self.new_files = []         # новые файлы, найденные при сверке
        self.session_path = None
        self._build()
        self.after(100, self._poll)

    def _build(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Корень:").pack(side="left")
        ttk.Entry(top, textvariable=self.root_dir, width=48).pack(side="left", padx=4)
        ttk.Button(top, text="Обзор", command=self._browse).pack(side="left")
        ttk.Label(top, text="Политика:").pack(side="left", padx=(12, 4))
        ttk.Combobox(top, textvariable=self.policy, width=12, state="readonly",
                     values=["oldest", "newest", "shortest", "shallowest"]).pack(side="left")
        ttk.Button(top, text="Сканировать", command=self._start_scan).pack(side="left", padx=8)
        ttk.Button(top, text="Политика ко всем", command=self._apply_policy_all).pack(side="left")

        pf = ttk.Frame(self, padding=(8, 0))
        pf.pack(fill="x")
        self.pbar = ttk.Progressbar(pf, mode="determinate", maximum=100)
        self.pbar.pack(side="left", fill="x", expand=True)
        self.pct = ttk.Label(pf, text="", width=24)
        self.pct.pack(side="left", padx=8)
        ttk.Label(pf, textvariable=self.status).pack(side="left")

        # панель ручного управления
        mid = ttk.Frame(self, padding=(8, 4))
        mid.pack(fill="x")
        ttk.Button(mid, text="→ KEEP", command=lambda: self._set_action("KEEP")).pack(side="left")
        ttk.Button(mid, text="→ DELETE", command=lambda: self._set_action("DELETE")).pack(side="left", padx=4)
        ttk.Button(mid, text="→ Переместить в…", command=self._move_selected).pack(side="left")
        ttk.Button(mid, text="Сбросить группу", command=self._reset_group).pack(side="left", padx=4)

        cols = ("path", "size", "mtime", "action", "dest")
        self.tree = ttk.Treeview(self, columns=cols, show="tree headings")
        for c, t in [("#0", "Группа"), ("path", "Путь"), ("size", "Размер"),
                     ("mtime", "mtime"), ("action", "Действие"), ("dest", "Куда")]:
            self.tree.heading(c, text=t)
        self.tree.column("path", width=560)
        self.tree.column("size", width=90, anchor="e")
        self.tree.column("mtime", width=100, anchor="e")
        self.tree.column("action", width=90)
        self.tree.column("dest", width=220)
        self.tree.pack(fill="both", expand=True, padx=8, pady=4)
        self.tree.bind("<Double-1>", self._toggle_action)
        self.tree.bind("<Button-3>", self._on_right_click)

        bottom = ttk.Frame(self, padding=8)
        bottom.pack(fill="x")
        ttk.Button(bottom, text="Экспорт XLSX", command=self._export_xlsx).pack(side="left")
        ttk.Button(bottom, text="Экспорт CSV", command=self._export_csv).pack(side="left", padx=6)
        ttk.Button(bottom, text="Экспорт HTML", command=self._export_html).pack(side="left")
        ttk.Button(bottom, text="Сохранить сессию", command=self._save_session).pack(side="left", padx=(16, 6))
        ttk.Button(bottom, text="Открыть сессию", command=self._open_session).pack(side="left")
        ttk.Button(bottom, text="Импорт плана", command=self._import_plan).pack(side="left", padx=6)
        ttk.Button(bottom, text="Выполнить (dry-run план)", command=self._execute).pack(side="right")

    def _browse(self):
        d = filedialog.askdirectory()
        if d:
            self.root_dir.set(d)

    # ---------- запуск ----------
    def _start_scan(self):
        root = self.root_dir.get()
        if not root or not os.path.isdir(root):
            messagebox.showerror("Ошибка", "Укажите существующую папку")
            return
        self.status.set("Сканирование...")
        self.pct.configure(text="")
        self.pbar.configure(mode="indeterminate")
        self.pbar.start(12)
        self._cur_phase = None
        threading.Thread(target=self._worker, args=(root,), daemon=True).start()

    def _worker(self, root):
        try:
            cache = HashCache(os.path.join(root, "dedupe_cache.json"))
            prog = lambda ph, d, t: self.q.put(("progress", ph, d, t))
            files = scan(root, exclude=EXCLUDE, on_progress=prog)
            self.q.put(("scanned", sorted(f.path for f in files)))
            groups = find_duplicates(files, cache, workers=4, on_progress=prog)
            cache.save()
            self.q.put(("done", groups, root))
        except Exception as e:
            self.q.put(("error", str(e)))

    def _reconcile_worker(self, groups, actions, dests, known, root):
        try:
            files = scan(root, exclude=EXCLUDE)
            g, a, d, missing, new, changed = reconcile(groups, actions, dests, known, files)
            self.q.put(("reconciled", g, a, d, missing, new, changed,
                        sorted(f.path for f in files)))
        except Exception as e:
            self.q.put(("error", str(e)))

    # ---------- приём сообщений ----------
    def _poll(self):
        try:
            while True:
                self._handle(self.q.get_nowait())
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _handle(self, msg):
        kind = msg[0]
        if kind == "progress":
            _, phase, done, total = msg
            if phase != self._cur_phase:
                self._cur_phase = phase
                self._t0 = time.time()
            if phase == "scan":
                self.status.set(f"Сканирование: файлов {done}")
                return
            name = "Частичный хэш" if phase == "partial" else "Полный хэш"
            pct = int(done * 100 / total) if total else 100
            if self.pbar["mode"] != "determinate":
                self.pbar.stop()
                self.pbar.configure(mode="determinate")
            self.pbar["value"] = pct
            eta = self._eta(done, total)
            self.status.set(f"{name}: {done}/{total}")
            self.pct.configure(text=f"{pct}%{('   ETA ' + eta) if eta else ''}")

        elif kind == "scanned":
            self.known = set(msg[1])
            self.status.set(f"Файлов: {len(self.known)}. Хэширование...")

        elif kind == "done":
            _, groups, root = msg
            self.pbar.stop()
            self.pbar.configure(mode="determinate")
            self.pbar["value"] = 100
            self.pct.configure(text="100%")
            self.new_files = []
            self._apply_groups(root, groups)

        elif kind == "reconciled":
            _, g, a, d, missing, new, changed, known = msg
            self.pbar.stop()
            self.pbar.configure(mode="determinate")
            self.pbar["value"] = 100
            self.pct.configure(text="100%")
            self.groups, self.actions, self.dests = g, a, d
            self.new_files = new
            self.known = set(known)
            self._refresh_tree()
            self._update_status()

            parts = [f"Групп: {len(g)}"]
            if missing:
                parts.append(f"исчезло с диска: {len(missing)}")
            if changed:
                parts.append(f"изменено: {len(changed)}")
            if new:
                parts.append(f"новых файлов: {len(new)}")
            self.status.set("Сверка: " + " · ".join(parts))

            txt = "Сверка с диском завершена.\n\n" + "\n".join(parts)
            if missing:
                txt += "\n\nУбраны из плана:\n" + "\n".join(missing[:15])
                if len(missing) > 15:
                    txt += f"\n… ещё {len(missing) - 15}"
            if new:
                txt += "\n\nНовые файлы (не проверялись):\n" + \
                       "\n".join(f.path for f in new[:15])
                if len(new) > 15:
                    txt += f"\n… ещё {len(new) - 15}"
            messagebox.showinfo("Сверка", txt)

        elif kind == "error":
            self.pbar.stop()
            self.pbar.configure(mode="determinate")
            self.status.set("Ошибка: " + msg[1])
            messagebox.showerror("Ошибка", msg[1])

    def _eta(self, done, total):
        if done <= 0 or total <= 0:
            return ""
        elapsed = time.time() - self._t0
        if elapsed <= 0:
            return ""
        remain = (total - done) / (done / elapsed)
        if remain < 1:
            return "<1с"
        if remain < 60:
            return f"{remain:.0f}с"
        m = remain / 60
        return f"{m:.0f}м" if m < 60 else f"{m/60:.1f}ч"

    # ---------- дерево ----------
    def _apply_groups(self, root, groups):
        self.groups = groups
        self.actions = default_actions(groups, self.policy.get())
        self.dests = {}
        self.new_files = []
        self._refresh_tree()
        self._update_status()

    def _refresh_tree(self):
        self.tree.delete(*self.tree.get_children())
        self.item_map.clear()
        for gi, g in enumerate(self.groups):
            gid = self.tree.insert(
                "", "end",
                text=f"Группа {gi+1} · {len(g)} × {human_size(g[0].size)}",
                values=("", human_size(g[0].size), "", "", ""))
            for f in g:
                act = self.actions.get(f.path, "KEEP")
                dest = self.dests.get(f.path, "") if act == "MOVE" else ""
                iid = self.tree.insert(gid, "end", text="", values=(
                    f.path, human_size(f.size), f"{f.mtime:.0f}", act, dest))
                self.item_map[iid] = (gi, f)
                self.tree.item(iid, tags=(act.lower(),))
            self.tree.item(gid, open=True)
        if self.new_files:
            nid = self.tree.insert(
                "", "end",
                text=f"Новые файлы ({len(self.new_files)}) — не в группах",
                values=("", "", "", "", ""), tags=("newgrp",))
            for f in self.new_files:
                self.tree.insert(nid, "end", text="", tags=("newgrp",),
                                 values=(f.path, human_size(f.size),
                                         f"{f.mtime:.0f}", "—", ""))
        self.tree.tag_configure("keep", background="#e8f5e9")
        self.tree.tag_configure("delete", background="#ffebee")
        self.tree.tag_configure("move", background="#fff8e1")
        self.tree.tag_configure("newgrp", background="#e3f2fd")

    def _update_status(self):
        vals = list(self.actions.values())
        freed = sum(f.size for g in self.groups for f in g
                    if self.actions.get(f.path) == "DELETE")
        self.status.set(f"Групп: {len(self.groups)} · "
                        f"KEEP {vals.count('KEEP')} · DELETE {vals.count('DELETE')} · "
                        f"MOVE {vals.count('MOVE')} · освободится {human_size(freed)}")

    def _selected_files(self):
        out = []
        for iid in self.tree.selection():
            if iid in self.item_map:
                gi, f = self.item_map[iid]
                out.append((gi, f))
        return out

    def _toggle_action(self, event):
        iid = self.tree.identify_row(event.y)
        if iid not in self.item_map:
            return
        gi, f = self.item_map[iid]
        cur = self.actions.get(f.path, "KEEP")
        new = "DELETE" if cur == "KEEP" else "KEEP"
        self.actions[f.path] = new
        self.dests.pop(f.path, None)
        self._refresh_tree()
        self._update_status()

    def _set_action(self, action, dest=None):
        files = self._selected_files()
        if not files:
            return
        for gi, f in files:
            self.actions[f.path] = action
            if action == "MOVE":
                self.dests[f.path] = dest or self.dests.get(f.path, "")
            else:
                self.dests.pop(f.path, None)
        self._refresh_tree()
        self._update_status()

    def _move_selected(self):
        if not self._selected_files():
            return
        d = filedialog.askdirectory(title="Куда переместить выбранные файлы")
        if d:
            self._set_action("MOVE", d)

    def _reset_group(self):
        gis = {gi for gi, fi in self._selected_files()}
        for gi in gis:
            g = self.groups[gi]
            for path, act in reset_group_actions(g, self.policy.get()).items():
                self.actions[path] = act
                self.dests.pop(path, None)
        self._refresh_tree()
        self._update_status()

    def _apply_policy_all(self):
        if not self.groups:
            return
        self.actions = default_actions(self.groups, self.policy.get())
        self.dests = {}
        self._refresh_tree()
        self._update_status()

    def _on_right_click(self, event):
        iid = self.tree.identify_row(event.y)
        if iid:
            self.tree.selection_set(iid)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="KEEP (сохранить)", command=lambda: self._set_action("KEEP"))
        menu.add_command(label="DELETE (в карантин)", command=lambda: self._set_action("DELETE"))
        menu.add_command(label="Переместить в папку…", command=self._move_selected)
        menu.add_separator()
        menu.add_command(label="Сбросить группу по политике", command=self._reset_group)
        menu.tk_popup(event.x_root, event.y_root)

    # ---------- экспорт / выполнение ----------
    def _export_html(self):
        out = filedialog.asksaveasfilename(defaultextension=".html",
                                           initialfile="dedupe_map.html",
                                           filetypes=[("HTML", "*.html")])
        if out:
            plan = build_plan(self.groups, self.actions, self.dests)
            plan_to_html(plan, self.root_dir.get(), out)
            self.status.set(f"Карта: {out}")

    def _export_csv(self):
        out = filedialog.asksaveasfilename(defaultextension=".csv",
                                           initialfile="dedupe_plan.csv",
                                           filetypes=[("CSV", "*.csv")])
        if out:
            plan = build_plan(self.groups, self.actions, self.dests)
            plan_to_csv(plan, out)
            self.status.set(f"CSV: {out}")

    def _export_xlsx(self):
        out = filedialog.asksaveasfilename(defaultextension=".xlsx",
                                           initialfile="dedupe_plan.xlsx",
                                           filetypes=[("Excel", "*.xlsx")])
        if out:
            plan = build_plan(self.groups, self.actions, self.dests)
            plan_to_xlsx(plan, out, self.root_dir.get())
            self.status.set(f"XLSX: {out}")

    # ---------- сессия / импорт плана ----------
    def _save_session(self):
        root = self.root_dir.get()
        if root and os.path.isdir(root):
            default = os.path.join(root, "dedupe_session.json")
        else:
            default = self.session_path or "dedupe_session.json"
        path = filedialog.asksaveasfilename(
            defaultextension=".json",
            initialfile=os.path.basename(default),
            initialdir=os.path.dirname(default) or ".",
            filetypes=[("Dedupe session", "*.json")])
        if not path:
            return
        save_session(path, root, self.policy.get(), self.groups,
                     self.actions, self.dests, self.known)
        self.session_path = path
        self.status.set(f"Сессия сохранена: {path}")

    def _open_session(self):
        path = filedialog.askopenfilename(
            title="Открыть сессию",
            filetypes=[("Dedupe session", "*.json"), ("Все файлы", "*.*")])
        if not path:
            return
        try:
            data = load_session(path)
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось открыть сессию:\n{e}")
            return
        self.session_path = path
        self.root_dir.set(data.get("root", ""))
        self.policy.set(data.get("policy", "oldest"))
        self.groups = data["groups"]
        self.actions = data["actions"]
        self.dests = data["dests"]
        self.known = set(data.get("known", []))
        self.new_files = []
        self._refresh_tree()
        self._update_status()

        root = self.root_dir.get()
        if root and os.path.isdir(root):
            self.status.set("Сверка с диском...")
            self.pbar.configure(mode="indeterminate")
            self.pbar.start(12)
            threading.Thread(
                target=self._reconcile_worker,
                args=(self.groups, self.actions, self.dests, set(self.known), root),
                daemon=True).start()
        else:
            self.status.set("Сессия загружена (папка недоступна — сверка пропущена)")

    def _import_plan(self):
        path = filedialog.askopenfilename(
            title="Импорт плана (CSV/XLSX)",
            filetypes=[("План", "*.xlsx *.csv"), ("Все файлы", "*.*")])
        if not path:
            return
        try:
            imported = import_plan(path)
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось прочитать план:\n{e}")
            return
        known_paths = {f.path for g in self.groups for f in g}
        applied = unknown = 0
        for p, (act, dest) in imported.items():
            if p in known_paths:
                self.actions[p] = act
                if act == "MOVE":
                    self.dests[p] = dest
                else:
                    self.dests.pop(p, None)
                applied += 1
            else:
                unknown += 1
        self._refresh_tree()
        self._update_status()
        messagebox.showinfo("Импорт плана",
                            f"Применено: {applied}\nНе найдено в текущих группах: {unknown}")

    # ---------- выполнение ----------
    def _execute(self):
        plan = build_plan(self.groups, self.actions, self.dests)
        n_del = sum(1 for e in plan if e.action == "DELETE")
        n_mv = sum(1 for e in plan if e.action == "MOVE")
        if n_del + n_mv == 0:
            return
        if not messagebox.askyesno("Подтверждение",
                f"DELETE → карантин: {n_del}\nMOVE → папки назначения: {n_mv}\n\n"
                "Файлы KEEP остаются на месте. Продолжить?"):
            return
        qdir = os.path.join(self.root_dir.get(), ".dedupe_quarantine")
        res = execute_plan(plan, self.root_dir.get(), qdir)

        gone = {src for src, _ in res["quarantine"] + res["moved"]}
        if gone:
            self.groups = [[f for f in g if f.path not in gone] for g in self.groups]
            self.groups = [g for g in self.groups if len(g) >= 2]
            kept = {f.path for g in self.groups for f in g}
            self.actions = {p: a for p, a in self.actions.items() if p in kept}
            self.dests = {p: d for p, d in self.dests.items() if p in kept}
            self._refresh_tree()
            self._update_status()

        self.status.set(f"Карантин: {len(res['quarantine'])} · "
                        f"Перемещено: {len(res['moved'])} · Ошибок: {len(res['errors'])}")
        msg = (f"В карантин: {len(res['quarantine'])}\n"
               f"Перемещено: {len(res['moved'])}\n"
               f"Ошибок: {len(res['errors'])}")
        if res["errors"]:
            msg += "\n\n" + "\n".join(f"{p}: {err}" for p, err in res["errors"][:10])
        messagebox.showinfo("Готово", msg)


if __name__ == "__main__":
    App().mainloop()