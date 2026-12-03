/** @odoo-module **/
import { Component, proxy, onMounted, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { deserializeDateTime, formatDateTime } from "@web/core/l10n/dates";
import { user } from "@web/core/user";

export class ChargebackDashboard extends Component {
    static template = "gt_chargeback_evidence_desk.Dashboard";
    props = useProps({ ...standardActionServiceProps });
    state = proxy({ loading: true, error: "", data: null, filters: {}, preset: "all" });
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.sequence = 0;
        onMounted(() => this.refresh());
    }
    async refresh() {
        const request = ++this.sequence;
        this.state.loading = true;
        this.state.error = "";
        try {
            const data = await this.orm.call("gt.chargeback.dashboard", "get_dashboard_data", [this.state.filters]);
            if (request === this.sequence) this.state.data = data;
        } catch (error) {
            if (request === this.sequence) {
                this.state.data = null;
                this.state.error = error.data?.name?.includes("AccessError")
                    ? "Access unavailable. Check your chargeback role and enabled companies."
                    : "Dashboard could not load. Check filter scope (maximum 5,000 cases) and retry.";
            }
        } finally {
            if (request === this.sequence) this.state.loading = false;
        }
    }
    filter(ev) {
        const key = ev.target.name;
        const value = ev.target.value;
        this.state.filters = { ...this.state.filters, [key]: key.endsWith("_id") ? (value ? Number(value) : false) : value };
        if (key === "company_id") {
            this.state.filters.provider_id = false;
            this.state.filters.reason_id = false;
            this.state.filters.user_id = false;
        }
        this.refresh();
    }
    preset(ev) {
        this.state.preset = ev.target.value;
        const now = luxon.DateTime.now().setZone(user.tz || "UTC");
        let start, end;
        switch (this.state.preset) {
            case "month": start = now.startOf("month"); end = now.endOf("month"); break;
            case "last_month": start = now.minus({ months: 1 }).startOf("month"); end = start.endOf("month"); break;
            case "30": start = now.minus({ days: 29 }); end = now; break;
            case "quarter": start = now.startOf("quarter"); end = now.endOf("quarter"); break;
            case "year": start = now.startOf("year"); end = now.endOf("year"); break;
            case "custom": return;
        }
        this.state.filters = { ...this.state.filters, date_from: start?.toISODate() || false, date_to: end?.toISODate() || false };
        this.refresh();
    }
    local(value) { return value ? formatDateTime(deserializeDateTime(value)) : "Unknown"; }
    reset() { this.state.filters = {}; this.state.preset = "all"; return this.refresh(); }
    number(value) { return value === null || value === undefined ? "Unavailable" : new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(value); }
    money(value, decimals) { return value === null || value === undefined ? "Unavailable" : new Intl.NumberFormat(undefined, { minimumFractionDigits: decimals, maximumFractionDigits: decimals }).format(value); }
    open(action) { return this.action.doAction(action); }
    openCase(id) { return this.open({ type: "ir.actions.act_window", res_model: "gt.chargeback.case", res_id: id, views: [[false, "form"]] }); }
    newCase() {
        const keys = ["company_id", "provider_id", "reason_id", ...(this.state.data?.manager ? ["user_id"] : [])];
        const context = Object.fromEntries(keys.filter(k => this.state.filters[k]).map(k => ["default_" + k, this.state.filters[k]]));
        return this.open({ type: "ir.actions.act_window", res_model: "gt.chargeback.case", views: [[false, "form"]], context });
    }
    analysis() {
        const source = this.state.data.cards.find(c => c.key === "total").action;
        return this.open({ ...source, name: "Chargeback Analysis - Case Counts", views: [[false, "graph"], [false, "pivot"], [false, "list"], [false, "form"]],
            context: { graph_measure: "__count__", pivot_measures: ["__count__"] } });
    }
    report() {
        const context = Object.fromEntries(Object.entries(this.state.filters).filter(([, v]) => v).map(([k,v]) => ["default_" + k,v]));
        return this.open({ type: "ir.actions.act_window", res_model: "gt.chargeback.analytics.wizard", views: [[false, "form"]], target: "new", context });
    }
    max(rows) { return Math.max(1, ...rows.map(r => r.count)); }
    moneyMax(rows) { return Math.max(1, ...rows.map(r => Math.abs(r.amount || 0))); }
    trendMax(rows) { return Math.max(1, ...rows.flatMap(r => [r.opened, r.closed])); }
}
registry.category("actions").add("gt_chargeback_evidence_desk.dashboard", ChargebackDashboard);
