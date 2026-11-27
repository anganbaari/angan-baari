/* Angan Baari admin: two small behaviors Unfold 0.91.0 doesn't provide
   out of the box (confirmed by reading its templates/app.js before
   writing this) -- loaded via UNFOLD["SCRIPTS"] (farmsite/settings.py),
   never edits the installed unfold package itself.

   1) Icon-only sidebar items (static/css/admin-theme.css, 768px-1279px
      rail) get a native title-attribute tooltip from their own hidden
      label text -- there is no title attribute on these links at all
      in stock Unfold.
   2) Under 768px, tapping outside the open mobile drawer closes it --
      stock Unfold can only close it via its own header "X" icon. */

document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('#nav-sidebar-apps ol li a').forEach(function (link) {
        if (link.title) {
            return;
        }
        var label = link.querySelector('span:not(.material-symbols-outlined)');
        if (label && label.textContent.trim()) {
            link.title = label.textContent.trim();
        }
    });

    document.addEventListener('click', function (event) {
        // Only the under-768px drawer -- the 768px-1279px rail is always
        // visible via CSS regardless of sidebarMobileOpen, so this must
        // not interfere there.
        if (window.innerWidth >= 768 || !window.Alpine) {
            return;
        }

        var data = window.Alpine.$data(document.body);
        if (!data || !data.sidebarMobileOpen) {
            return;
        }

        // Never close on a click that opens/closes the drawer itself --
        // Alpine's own handler on that element already toggles the
        // state; let it, instead of racing it.
        if (event.target.closest('[x-on\\:click="sidebarMobileOpen = !sidebarMobileOpen"]')) {
            return;
        }

        var sidebar = document.getElementById('nav-sidebar-inner');
        if (sidebar && !sidebar.contains(event.target)) {
            data.sidebarMobileOpen = false;
        }
    });
});
