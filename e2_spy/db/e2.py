import contextlib
import datetime as dt
import decimal
import logging

import pymssql

log = logging.getLogger(__name__)


class E2Database:
    def __init__(self, cnx_details: dict) -> None:
        self.cnx = pymssql.connect(**cnx_details, as_dict=True)

    def action_summary(
        self, start_date: dt.date, end_date: dt.date, users: list[str]
    ) -> list:
        sql = """
            select
                a.action_code, a.action_id, a.completed_date,
                datediff(day, a.entered_date, a.completed_date) days_to_complete,
                a.description, a.entered_date, a.followup_by_user_code,
                a.followup_completed, a.notes, o.order_number, a.status,
                (datediff(day, a.entered_date, a.completed_date) + 1) -
                (datediff(wk, a.entered_date, a.completed_date) * 2) -
                (case when datename(dw, a.entered_date) = 'Sunday' then 1 else 0 end) -
                (case
                    when datename(dw, a.completed_date) = 'Saturday' then 1 else 0
                end) business_days_to_complete
            from action a
            left join order_header o on o.order_header_id = a.order_header_id
            where a.order_header_id is not null
            and a.entered_date between %s and %s
        """
        if users:
            sql = f"""{sql}
            and a.followup_by_user_code in %s
            """
        params = (
            start_date,
            end_date + dt.timedelta(days=1),
            users,
        )
        return self.q(sql, params)

    def closed_jobs(self) -> list:
        sql = """
            select
                oh.customer_code, oh.customer_po_number, od.date_closed, od.job_number,
                oh.order_number, od.part_description, od.part_number
            from order_detail od
            left join order_header oh on oh.order_header_id = od.order_header_id
            where oh.company_code = 'spmtech'
            and od.status = 'closed'
            order by od.date_closed desc
        """
        return self.q(sql)

    def contacts_list(self) -> list:
        sql = """
            select
                case
                    when c.customer_code_id is not null then 'Customer'
                    when c.vendor_code_id is not null then 'Vendor'
                end contact_type,
                coalesce(cu.customer_name, '') customer_name,
                coalesce(v.vendor_name, '') vendor_name, c.contact_name,
                coalesce(c.phone_number, '') phone_number,
                coalesce(c.email_address, '') email,
                coalesce(c.title, '') title
            from contact_header c
            left join customer_code cu on cu.customer_code_id = c.customer_code_id
            left join vendor_code v on v.vendor_code_id  = c.vendor_code_id
            where c.company_code = 'spmtech'
            and c.contact_name is not null
            order by contact_type, customer_name, vendor_name, contact_name
        """
        return self.q(sql)

    def customer_list(self) -> list:
        sql = """
            select
                c.customer_code,
                c.customer_name,
                a.street_address,
                a.city,
                a.state_code,
                a.postal_code,
                a.address_type
            from customer_code c
            left join address a on a.customer_code_id = c.customer_code_id
            where c.company_code = 'spmtech'
            and c.customer_code is not null
            order by c.customer_code, a.address_id
        """
        return self.q(sql)

    def days_since_last_activity(self) -> list:
        sql = """
            select
                c.job_number, c.part_number,
                coalesce(c.part_description, '') as part_description, c.current_step,
                coalesce(ns.work_center, ns.vendor_code, 'LAST STEP') next_step,
                c.actual_start_date, c.actual_end_date,
                datediff(
                    day,
                    (select max(v) from (values
                        (c.actual_start_date), (c.actual_end_date)) as value(v)),
                    sysdatetime()
                ) as days_since_last_activity
            from (
                select
                    job_number, part_number, part_description,
                    coalesce(work_center, vendor_code) current_step,
                    actual_start_date, actual_end_date, item_number,
                    row_number() over (partition by job_number order by item_number) z
                from schedule_detail
                where schedule_header_id = 50
                and step_status in ('current', 'pending')
            ) c
            left join schedule_detail ns on
                ns.schedule_header_id = 50 and ns.job_number = c.job_number
                and ns.item_number = c.item_number + 1
            where z = 1
            order by days_since_last_activity desc
        """
        return self.q(sql)

    def get_departments_list(self) -> list[str]:
        sql = """
            select distinct department_name
            from schedule_detail
            where len(department_name) > 0
            order by department_name
        """
        return [row.get("department_name") for row in self.q(sql)]

    def get_followup_user_code_list(self) -> list[str]:
        sql = """
            select distinct followup_by_user_code
            from action
            where len(followup_by_user_code) > 0
            order by followup_by_user_code
        """
        return [row.get("followup_by_user_code") for row in self.q(sql)]

    def get_work_centers_list(self) -> list[str]:
        sql = """
            select work_center
            from work_center
            where company_code = 'spmtech'
            and len(work_center) > 0
            order by work_center
        """
        return [row.get("work_center") for row in self.q(sql)]

    def get_loading_summary(
        self, departments: list[str], work_centers: list[str]
    ) -> list:
        sql = """
            select
                sd.department_name, sd.job_number, sd.work_center, sd.priority,
                sd.part_number, sd.part_description,
                sd.quantity_to_make, sd.quantity_open,
                sd.scheduled_start_date start_date,
                sd.scheduled_end_date end_date, sd.due_date,
                coalesce(ns.work_center, ns.vendor_code, 'LAST STEP') next_step
            from (
                select
                    department_name, due_date, item_number, job_number,
                    part_description, part_number, priority, quantity_open,
                    quantity_to_make, schedule_job_id, scheduled_end_date,
                    scheduled_start_date, step_number, work_center,
                    row_number() over (partition by job_number order by item_number) z
                from schedule_detail
                where schedule_header_id = 50
                and department_name in %s
                and work_center in %s
                and scheduled_start_date < %s
                and step_status in ('current', 'pending')) sd
            left join schedule_detail ns
                on ns.schedule_job_id = sd.schedule_job_id
                and ns.item_number = sd.item_number + 1
            where z = 1
            order by priority
        """
        today = dt.datetime.now(dt.UTC).astimezone().date()
        params = (departments, work_centers, today + dt.timedelta(days=1))
        return self.q(sql, params)

    def gl_accounts_list(self) -> list:
        sql = """
            select gl_account, description, gl_group_code, account_type
            from gl_account
            where company_code = 'spmtech'
        """
        return self.q(sql)

    def income_statement(
        self, department: str, start_date: dt.date, end_date: dt.date
    ) -> list:
        department_patterns = {
            "shop": "%.1%",
            "processing": "%.2%",
            "manufacturing": "%.6%",
            "quality": "%.7%",
            "sales": "%.8%",
            "accounting": "%.9%",
        }
        start_period = start_date.strftime("%Y%m")
        end_period = end_date.strftime("%Y%m")
        if department == "~all":
            gl_account_filter = ""
            params = (start_period, end_period)
        else:
            gl_account_filter = "where gl_account like %s"
            params = (department_patterns.get(department), start_period, end_period)
        sql = f"""
            with a as (
                select
                    company_code, gl_account_id, gl_account, active, description,
                    gl_group_code, account_type
                from gl_account
                {gl_account_filter}
            ),
            b as (
                select gl_account_id, sum(amount) total_amount
                from gl_balance
                where period_number between %s and %s
                group by gl_account_id
            )
            select
                a.gl_account, a.active, a.description, a.gl_group_code, a.account_type,
                coalesce(b.total_amount, 0) total_amount
            from a
            left join b on b.gl_account_id = a.gl_account_id
            order by a.gl_account
        """  # noqa: S608
        return self.q(sql, params)

    def inventory_count_sheet(
        self,
        product_codes: list[str],
        include_active_parts: bool = True,
        include_inactive_parts: bool = True,
    ) -> list[dict]:
        where_clause = (
            "where p.company_code = 'spmtech' "
            "and p.part_number is not null and p.part_number <> ''"
        )
        params = None
        if len(product_codes) > 0:
            where_clause = f"{where_clause} and p.product_code in %s"
            params = (product_codes,)

        if include_active_parts and not include_inactive_parts:
            where_clause = f"{where_clause} and p.active = 1"
        elif include_inactive_parts and not include_active_parts:
            where_clause = f"{where_clause} and (p.active = 0 or p.active is null)"

        sql = f"""
            with o as (
                select
                    part_number_id,
                    material_location_code,
                    sum(stocking_quantity) quantity
                from order_material
                where warehouse_code = 'main'
                and status = 'available'
                group by part_number_id, material_location_code
            )
            select
                p.part_number,
                p.part_number_id,
                p.revision_level revision,
                p.active part_active,
                p.description part_description,
                p.product_code,
                o.material_location_code location,
                o.quantity
            from part_number p
            left join o on o.part_number_id = p.part_number_id
            {where_clause}
            order by p.part_number, p.part_number_id
        """  # noqa: S608

        return [
            {
                "part_number": r["part_number"],
                "revision": r["revision"],
                "part_active": bool(r["part_active"]),
                "location": r["location"] or "",
                "part_description": r["part_description"],
                "product_code": r["product_code"],
                "quantity": self.remove_exponent(decimal.Decimal(r["quantity"]))
                if r["quantity"] is not None
                else "",
            }
            for r in self.q(sql, params)
        ]

    def job_performance(
        self, start_date: dt.date, end_date: dt.date, get_all: bool = False
    ) -> list:
        if get_all:
            date_closed_filter = ""
        else:
            date_closed_filter = "and cast(o.date_closed as date) between %s and %s"
        sql = f"""
            with h as (
                select
                    order_detail_id,
                    sum(total_estimated_hours) total_estimated_hours,
                    sum(total_actual_hours) total_actual_hours
                from routing_header
                where order_detail_id is not null
                and status in ('Current', 'Finished')
                group by order_detail_id
            )
            select
                cast(o.date_closed as date) date_closed,
                o.job_number,
                o.part_description,
                o.part_number,
                cast(
                    case
                        when h.total_estimated_hours > 0
                        then h.total_actual_hours / h.total_estimated_hours * 100
                        else 0
                    end
                as int) performance,
                o.product_code,
                coalesce(h.total_estimated_hours, 0) total_estimated_hours,
                coalesce(h.total_actual_hours, 0) total_actual_hours,
                cast(o.quantity_to_make as int) quantity_to_make,
                cast(p.revision_date as date) part_revision_date
            from order_detail o
            left join h on h.order_detail_id = o.order_detail_id
            left join part_number p on p.part_number_id = o.part_number_id
            where o.company_code = 'spmtech'
            and o.status = 'closed'
            {date_closed_filter}
            order by o.date_closed desc
        """  # noqa: S608
        params = (
            start_date,
            end_date,
        )
        return self.q(sql, params)

    def open_sales_report(self) -> list:
        sql = """
            with jpo as (
                select
                    j.job_number,
                    string_agg(p.vendor_name, char(10))
                        within group (order by p.po_number) vendor,
                    string_agg(p.po_number, char(10))
                        within group (order by p.po_number) vendor_po,
                    string_agg(format(p.po_date, 'yyyy-MM-dd'), char(10))
                        within group (order by p.po_number) as po_date,
                    string_agg(format(p.due_date, 'yyyy-MM-dd'), char(10))
                        within group (order by p.po_number) po_due_date
                from (
                    select distinct m.job_number, m.po_header_id
                    from order_material m
                    where m.po_header_id is not null
                ) j
                left join po_header p on p.po_header_id = j.po_header_id
                group by j.job_number
            ),
            jcs as (
                select job_number, current_step
                from (
                    select
                        job_number, coalesce(work_center, vendor_code) current_step,
                        row_number() over (
                            partition by job_number order by item_number
                        ) z
                    from schedule_detail
                    where schedule_header_id = 50
                    and step_status in ('current', 'pending')
                ) c
                where z = 1
            )
            select
                od.job_number,
                od.priority,
                oh.order_type,
                od.status,
                od.grid_parent_job_number parent_job_number,
                od.part_number,
                od.part_description,
                coalesce(jcs.current_step, '') current_step,
                od.quantity_to_make,
                od.quantity_open,
                oh.customer_code,
                oh.customer_po_number customer_po,
                coalesce(sj.sales_amount, od.gross_amount) sales_amount,
                coalesce(format(oh.order_date, 'yyyy-MM-dd'), '') order_date,
                coalesce(format(od.projected_ship_date, 'yyyy-MM-dd'), '') ship_by_date,
                coalesce(format(sj.scheduled_end_date, 'yyyy-MM-dd'), '')
                    scheduled_end_date,
                jpo.vendor,
                jpo.vendor_po,
                jpo.po_date,
                jpo.po_due_date
            from order_detail od
            left join order_header oh on oh.order_header_id = od.order_header_id
            left join jcs on jcs.job_number = od.job_number
            left join schedule_job sj on sj.order_detail_id = od.order_detail_id
                and sj.schedule_header_id = 50
            left join jpo on jpo.job_number = od.job_number
            where od.company_code = 'spmtech'
            and od.status in ('firm', 'hold', 'in process', 'released')
            order by od.priority
        """
        return self.q(sql)

    def part_dates(self, part_numbers: list[str]) -> dict[str, dict]:
        if not part_numbers:
            return {}
        placeholders = ", ".join(["%s"] * len(part_numbers))
        sql = f"""
            select
                part_number,
                revision_date,
                date_routed,
                entered_date at time zone 'Central Standard Time' as entered_date
            from part_number
            where part_number in ({placeholders})
        """  # noqa: S608
        log.debug(sql)
        log.debug(part_numbers)
        return {
            row.get("part_number"): {
                "entered_date": row.get("entered_date"),
                "revision_date": row.get("revision_date"),
                "routed_date": row.get("date_routed"),
            }
            for row in self.q(sql, tuple(part_numbers))
        }

    def period_list(self, start_date: dt.date, end_date: dt.date) -> list:
        start_period = start_date.strftime("%Y%m")
        end_period = end_date.strftime("%Y%m")
        sql = """
            select period_number
            from period_number
            where period_number between %s and %s
            order by period_number
        """
        params = (start_period, end_period)
        return [row.get("period_number") for row in self.q(sql, params)]

    def product_codes(self) -> list[str]:
        sql = """
            select distinct product_code
            from part_number
            where product_code is not null and product_code <> ''
            and company_code = 'SPMTECH'
            order by product_code
        """
        return [row["product_code"] for row in self.q(sql)]

    def q(self, sql: str, params: tuple | None = None) -> list:
        if params is None:
            params = ()
        with contextlib.closing(self.cnx.cursor()) as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def remove_exponent(self, d: decimal.Decimal) -> decimal.Decimal:
        return d.quantize(decimal.Decimal(1)) if d == d.to_integral() else d.normalize()

    def sales_summary(self, start_date: dt.date, end_date: dt.date) -> list[dict]:
        sql = """
            select
                bh.invoice_number,
                cast(bh.invoice_date as date) invoice_date,
                bh.period_number period,
                bh.customer_code,
                bh.customer_name,
                bd.job_number,
                coalesce(bd.work_code, 'UNSPECIFIED') market,
                bd.part_number,
                bd.revision_level revision,
                bd.quantity_ordered qty_ordered,
                bd.quantity_shipped qty_shipped,
                bd.unit_of_measure unit,
                bd.unit_price,
                bd.product_code,
                coalesce(cd.salesman_code, 'UNSPECIFIED') salesman,
                bd.part_description,
                ad.gl_account,
                ga.description gl_account_description,
                ad.amount_credit amount
            from billing_header bh
            left join billing_detail bd on bd.billing_header_id = bh.billing_header_id
            left join commission_distribution cd
                on cd.billing_detail_id = bd.billing_detail_id
            left join accounting_distribution ad
                on ad.billing_detail_id = bd.billing_detail_id
                and ad.account_type in ('miscellaneous charge', 'total')
            left join gl_account ga on ga.gl_account = ad.gl_account
            where bh.company_code = 'spmtech' and bh.invoice_number is not null
            and cast(bh.invoice_date as date) between %s and %s
            order by bh.invoice_number, bd.item_number
        """
        params = (
            start_date,
            end_date,
        )
        return [
            {
                "invoice_number": r["invoice_number"],
                "invoice_date": r["invoice_date"],
                "period": r["period"],
                "customer_code": r["customer_code"],
                "customer_name": r["customer_name"],
                "job_number": r["job_number"],
                "market": r["market"],
                "part_number": r["part_number"],
                "revision": r["revision"],
                "qty_ordered": int(r["qty_ordered"]),
                "qty_shipped": int(r["qty_shipped"]),
                "unit": r["unit"],
                "unit_price": r["unit_price"],
                "product_code": r["product_code"],
                "salesman": r["salesman"],
                "part_description": r["part_description"],
                "gl_account": r["gl_account"]
                if "." in r["gl_account"]
                else f"{r['gl_account']}.000",
                "gl_account_description": r["gl_account_description"],
                "amount": r["amount"],
            }
            for r in self.q(sql, params)
        ]

    def service_vendors_list(self) -> list:
        sql = """
            select s.service_code, o.vendor_code, o.is_default, o.lead_time_days
            from service_code s
            left join outside_service_header o on o.service_code_id = s.service_code_id
            where s.company_code = 'spmtech'
            and s.service_code is not null
            order by s.service_code, o.is_default desc, o.vendor_code
        """
        return self.q(sql)
