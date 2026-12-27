"""Protected Store startup and closed-session local profile administration."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from tkinter import StringVar, Tk, filedialog, messagebox, simpledialog, ttk
from uuid import UUID, uuid4

from config.protected_preferences import ProtectedPreferencesStore
from config.runtime_preferences import protected_runtime_preferences
from config.theme import get_surface_palette, prepare_ttk_window
from core.protected_administration import ImportKind, ProtectedAdministration
from core.protected_profile_selection import ProtectedProfileSelection, SelectionCondition
from core.protected_state_store import ProtectedSnapshot
from frontend.ui_dialogs.section_widgets import create_scrollable_content
from i18n import t
from utils import DataStoreError

_SETTABLE = {
    SelectionCondition.HISTORY_AMBIGUOUS,
    SelectionCondition.MISSING_WITH_LOCK,
    SelectionCondition.STRUCTURAL_DAMAGE,
    SelectionCondition.AUTHENTICATED_MARKER,
    SelectionCondition.RETIRED_SELECTION_ABSENT,
}
_STAGEABLE = {
    SelectionCondition.EMPTY_WITHOUT_HISTORY_EVIDENCE,
    SelectionCondition.AUTHENTICATED_MARKER,
    SelectionCondition.RETIRED_SELECTION_ABSENT,
}
_MAPPING = _STAGEABLE | {SelectionCondition.HISTORY_AMBIGUOUS}


def show_store_administration(
    selection: ProtectedProfileSelection,
    preferences: ProtectedPreferencesStore,
) -> ProtectedSnapshot | None:
    """Return exact selector review only for deliberate open, after destroying the root.

    No AppService is constructed here, and all mutations use reviewed admin
    operations with the registry activity lease. A failed operation closes the
    UI rather than automatically retrying uncertain mutations.
    """
    snapshot = preferences.load()
    with protected_runtime_preferences(snapshot.preferences):
        return _show_administration(ProtectedAdministration(selection))


def _show_administration(admin: ProtectedAdministration) -> ProtectedSnapshot | None:
    registry = admin.selection
    root = Tk()
    result: ProtectedSnapshot | None = None
    displayed_active: UUID | None = None
    failed = False
    busy = False

    def fail() -> None:
        nonlocal failed
        if failed:
            return
        failed = True
        try:
            messagebox.showerror(t("store.title"), t("store.failure"), parent=root)
        except BaseException:
            pass
        root.quit()

    def callback_error(*_args: object) -> None:
        # Never pass the underlying exception to Tk's default reporter.
        fail()

    try:
        root.report_callback_exception = callback_error
        prepare_ttk_window(root)
        root.title(t("store.title"))
        root.minsize(820, 620)
        root.geometry("900x720")
        container, _, content = create_scrollable_content(root, get_surface_palette().panel_bg)
        container.pack(fill="both", expand=True)
        body = ttk.Frame(content, padding=18)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1, uniform="store-actions")
        body.columnconfigure(1, weight=1, uniform="store-actions")
        palette = get_surface_palette()
        style = ttk.Style(root)
        style.configure(
            "StoreAction.TButton",
            background=palette.panel_raised_bg,
            foreground=palette.hero_fg,
        )
        style.map(
            "StoreAction.TButton",
            background=[("disabled", palette.panel_bg), ("active", palette.panel_highlight)],
            foreground=[("disabled", palette.subtle_fg)],
        )
        ttk.Label(body, text=t("store.title"), style="CardTitle.TLabel").grid(
            row=0,
            column=0,
            columnspan=2,
            sticky="w",
        )
        ttk.Label(body, text=t("store.intro"), wraplength=800, justify="left").grid(
            row=1,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(5, 10),
        )
        status = StringVar(master=root)
        ttk.Label(body, textvariable=status, wraplength=800, justify="left").grid(
            row=2,
            column=0,
            columnspan=2,
            sticky="ew",
        )
        target = StringVar(master=root)
        combo = ttk.Combobox(body, textvariable=target, state="readonly", width=48)
        ttk.Label(body, text=t("store.slot")).grid(
            row=3,
            column=0,
            columnspan=2,
            sticky="w",
            pady=6,
        )
        combo.grid(row=4, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Label(
            body,
            text=t("store.selection_hint"),
            wraplength=800,
            justify="left",
        ).grid(row=5, column=0, columnspan=2, sticky="ew", pady=(2, 8))
        buttons: dict[str, ttk.Button] = {}

        def chosen() -> UUID:
            slot = UUID(hex=target.get())
            if slot not in admin.slots():
                raise DataStoreError("Choose an existing explicit slot.")
            return slot

        def confirm(key: str, **details: str) -> bool:
            return messagebox.askyesno(
                t("store.title"),
                t(key, **details),
                default=messagebox.NO,
                parent=root,
            )

        def notice(key: str, **details: str) -> None:
            messagebox.showinfo(t("store.title"), t(key, **details), parent=root)

        def password(*, new: bool) -> str | None:
            value = simpledialog.askstring(
                t("store.title"),
                t("store.password_new" if new else "store.password_restore"),
                show="*",
                parent=root,
            )
            if value is None:
                return None
            if new:
                if not 12 <= len(value) <= 1024:
                    notice("store.password_length")
                    return None
                second = simpledialog.askstring(
                    t("store.title"),
                    t("store.password_repeat"),
                    show="*",
                    parent=root,
                )
                if second != value:
                    notice("store.password_mismatch")
                    return None
            return value

        def refresh(preferred: UUID | None = None) -> None:
            nonlocal displayed_active
            condition = registry.inspect_selection()
            slots = admin.slots()
            active = admin.selected_slot()
            displayed_active = active
            status.set(
                t("store.state." + condition.value)
                + ("\n" + t("store.active", slot=active.hex) if active is not None else "")
            )
            combo.configure(values=[slot.hex for slot in slots])
            current = preferred.hex if preferred is not None else target.get()
            target.set(current if current in [slot.hex for slot in slots] else "")
            has_target = bool(target.get())
            target_is_active = active is not None and target.get() == active.hex
            allowed = {
                "open": condition is SelectionCondition.AUTHENTICATED_MARKER,
                "blank": condition in _STAGEABLE,
                "restore": condition in _STAGEABLE,
                "legacy": condition in _STAGEABLE,
                "select": condition in _SETTABLE and has_target and not target_is_active,
                "map": condition in _MAPPING and has_target and not target_is_active,
                "orphans": condition in _MAPPING and has_target,
                "backup": condition is SelectionCondition.AUTHENTICATED_MARKER,
                "delete": condition is SelectionCondition.AUTHENTICATED_MARKER and has_target,
            }
            for key, enabled in allowed.items():
                buttons[key].configure(state="normal" if enabled else "disabled")

        def open_app() -> None:
            nonlocal result
            if displayed_active is None:
                raise DataStoreError("No authenticated selected profile.")
            result = admin.review_open(displayed_active)
            root.quit()

        def blank() -> None:
            context, slot = admin.review_blank(), uuid4()
            if confirm("store.confirm_blank", slot=slot.hex):
                plan = admin.stage_blank(context, slot, confirmed=True)
                refresh(plan.slot_id)
                notice("store.staged", slot=slot.hex)

        def backup() -> None:
            destination = filedialog.asksaveasfilename(
                parent=root,
                title=t("store.backup"),
                defaultextension=".ttbackup",
                filetypes=[("TransTools", "*.ttbackup")],
            )
            if not destination:
                return
            plan = registry.review_selected_backup(Path(destination))
            secret = password(new=True)
            if secret is not None and confirm(
                "store.confirm_backup",
                slot=plan.stage.slot_id.hex,
                path=str(plan.destination),
            ):
                registry.backup_selected(plan, secret, confirmed=True)
                notice("store.backup_done")

        def restore() -> None:
            source = filedialog.askopenfilename(
                parent=root,
                title=t("store.restore"),
                filetypes=[("TransTools", "*.ttbackup")],
            )
            if not source:
                return
            secret = password(new=False)
            if secret is None:
                return
            slot = uuid4()
            if registry.inspect_selection() is SelectionCondition.AUTHENTICATED_MARKER:
                review = registry.review_restore_to_new_slot(Path(source), secret, slot)
                if not review.ready:
                    raise DataStoreError("Backup is not ready for restoration.")
                if not confirm("store.confirm_restore", slot=slot.hex, path=source):
                    return
                staged = registry.restore_to_new_slot(review, secret, confirmed=True)
            else:
                plan = admin.review_import(ImportKind.ARCHIVE, Path(source), slot, secret)
                if not confirm("store.confirm_restore", slot=slot.hex, path=source):
                    return
                staged = admin.stage_import(plan, secret, confirmed=True)
            refresh(staged.slot_id)
            notice("store.staged", slot=slot.hex)

        def legacy() -> None:
            if not confirm("store.confirm_legacy_closed"):
                return
            source = filedialog.askdirectory(parent=root, title=t("store.legacy"), mustexist=True)
            if not source:
                return
            slot = uuid4()
            plan = admin.review_import(ImportKind.LEGACY, Path(source), slot)
            if confirm(
                "store.confirm_legacy",
                slot=slot.hex,
                path=source,
                count=str(plan.unresolved),
            ):
                staged = admin.stage_import(plan, confirmed=True)
                refresh(staged.slot_id)
                notice(
                    "store.staged_legacy" if not staged.ready else "store.staged",
                    slot=slot.hex,
                    count=str(staged.unresolved_references),
                )

        def select() -> None:
            slot = chosen()
            review = admin.review_selection(slot)
            if confirm(
                "store.confirm_select." + review.condition.value,
                slot=slot.hex,
            ):
                admin.select(review, confirmed=True)
                refresh(slot)
                notice("store.selected", slot=slot.hex)

        def map_audio() -> None:
            slot = chosen()
            if not confirm("store.confirm_legacy_closed"):
                return
            source = filedialog.askdirectory(parent=root, title=t("store.map"), mustexist=True)
            if not source:
                return
            plan = admin.review_mapping(slot, Path(source))
            mappings = len(plan.mapping.mappings)
            if not mappings:
                notice("store.no_mapping")
                return
            if confirm(
                "store.confirm_mapping",
                slot=slot.hex,
                count=str(mappings),
                remaining=str(plan.mapping.unresolved_count),
            ):
                staged = admin.map_legacy_audio(plan, confirmed=True)
                refresh(slot)
                notice("store.mapped", count=str(staged.unresolved_references))

        def recover_orphans() -> None:
            slot = chosen()
            plan = admin.review_orphans(slot)
            count = len(plan.recovery.recovered)
            if not count:
                notice("store.no_orphans")
                return
            if confirm("store.confirm_orphans", slot=slot.hex, count=str(count)):
                recovered = admin.recover_orphans(plan, confirmed=True)
                refresh(slot)
                notice("store.orphans_recovered", count=str(recovered))

        def delete() -> None:
            slot = chosen()
            if admin.selected_slot() == slot:
                selected = registry.review_selected_deletion()
                if selected.target.slot_id != slot:
                    raise DataStoreError("Selected slot changed.")
                if confirm("store.confirm_delete_selected", slot=slot.hex):
                    registry.delete_selected_slot(selected, confirmed=True)
                    refresh()
                    notice("store.deleted")
            else:
                inactive = registry.review_inactive_deletion(slot)
                if confirm("store.confirm_delete", slot=slot.hex):
                    registry.delete_inactive_slot(inactive, confirmed=True)
                    refresh()
                    notice("store.deleted")

        def guarded(action: Callable[[], None]) -> None:
            nonlocal busy
            if busy or failed:
                return
            busy = True
            try:
                action()
            except BaseException:
                fail()
            finally:
                busy = False

        def close() -> None:
            if not busy:
                root.quit()

        actions = [
            ("open", open_app),
            ("select", select),
            ("blank", blank),
            ("restore", restore),
            ("legacy", legacy),
            ("backup", backup),
            ("map", map_audio),
            ("orphans", recover_orphans),
            ("delete", delete),
        ]
        for index, (key, action) in enumerate(actions):
            button = ttk.Button(
                body,
                text=t("store." + key),
                command=lambda action=action: guarded(action),
                style="StoreAction.TButton",
            )
            button.grid(
                row=6 + index // 2,
                column=index % 2,
                sticky="ew",
                padx=4,
                pady=4,
            )
            buttons[key] = button
        ttk.Button(body, text=t("menu.close"), command=close, style="StoreAction.TButton").grid(
            row=6 + (len(actions) + 1) // 2,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(10, 0),
        )
        combo.bind("<<ComboboxSelected>>", lambda _event: guarded(refresh))
        root.protocol("WM_DELETE_WINDOW", close)
        refresh()
        root.mainloop()
    except BaseException:
        fail()
    finally:
        root.destroy()
    if failed:
        raise DataStoreError("Protected administration could not be completed; preserve evidence.")
    return result
