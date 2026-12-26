"""PROTOTYPE (issue #84), S3: Z3 on the hardest predicates of the development corpus.

Each predicate is encoded by hand: T-SQL's three-valued logic as a pair (is true, is false), strings as bounded arrays
of characters compared case-insensitively with trailing spaces ignored, subqueries over a bounded number of rows, and
the implicit conversions of the predicate written out. The solver gives an input that makes it true and one that does
not; each is then loaded into SQL Server and the original text evaluated there, which is the only judge of the encoding.
`bounds` says what makes an encoding partial (criteria.md). A predicate with no encoding here is unmodelled, with why.
"""
from __future__ import annotations

import datetime
import time
import uuid

import z3

import common
import select_predicates
from migrt.sources.sqlserver.connection import Connection

TIMEOUT_MS = 10_000
ROWS = 3
ALPHABET = [32, *range(48, 58), *range(65, 91), *range(97, 123)]     # space, digits, ASCII letters
EPOCH = datetime.date(1900, 1, 1)
TICKS_A_DAY = 24 * 60 * 60 * 300


# ---------------------------------------------------------------------------- three-valued logic

class Truth:
    """A T-SQL truth value: `t` it is TRUE, `f` it is FALSE, neither UNKNOWN."""

    def __init__(self, t, f):
        self.t, self.f = t, f

    def __and__(self, other):
        return Truth(z3.And(self.t, other.t), z3.Or(self.f, other.f))

    def __or__(self, other):
        return Truth(z3.Or(self.t, other.t), z3.And(self.f, other.f))

    def __invert__(self):
        return Truth(self.f, self.t)


def known(condition, *nulls) -> Truth:
    present = z3.Not(z3.Or(*nulls)) if nulls else z3.BoolVal(True)
    return Truth(z3.And(present, condition), z3.And(present, z3.Not(condition)))


def two_valued(condition) -> Truth:
    return Truth(condition, z3.Not(condition))


class Encoding:
    def __init__(self):
        self.constraints: list = []
        self.n = 0

    def fresh(self, name: str):
        self.n += 1
        return f"{name}_{self.n}"

    def integer(self, name: str, nullable: bool = True, low: int = -2**31, high: int = 2**31 - 1) -> "Value":
        value, null = z3.Int(self.fresh(name)), z3.Bool(self.fresh(name + "_null"))
        self.constraints += [value >= low, value <= high]
        if not nullable:
            self.constraints.append(z3.Not(null))
        return Value(value, null, str)

    def date(self, name: str, nullable: bool = True, kind: str = "date") -> "Value":
        """Days from 1900-01-01, within 1900 to 9999 (datetime's and date's common range)."""
        value = self.integer(name, nullable, 0, (datetime.date(9999, 12, 31) - EPOCH).days)
        value.literal = lambda v: f"'{(EPOCH + datetime.timedelta(days=int(v))):%Y%m%d}'"
        return value

    def moment(self, name: str, nullable: bool = True) -> "Value":
        """A datetime, over its whole range (1753 to 9999): ticks of 1/300 s from 1900-01-01."""
        value = self.integer(name, nullable, (datetime.date(1753, 1, 1) - EPOCH).days * TICKS_A_DAY,
                             ((datetime.date(9999, 12, 31) - EPOCH).days + 1) * TICKS_A_DAY - 1)

        def literal(ticks: int) -> str:
            days, within = divmod(int(ticks), TICKS_A_DAY)
            made = datetime.datetime.combine(EPOCH, datetime.time()) + datetime.timedelta(
                days=days, milliseconds=round(within * 10 / 3))
            return f"'{made:%Y%m%d %H:%M:%S}.{made.microsecond // 1000:03d}'"

        value.literal = literal
        return value

    def string(self, name: str, length: int, nullable: bool = True, alphabet=ALPHABET) -> "String":
        chars = [z3.Int(self.fresh(f"{name}_c{i}")) for i in range(length)]
        size, null = z3.Int(self.fresh(name + "_len")), z3.Bool(self.fresh(name + "_null"))
        self.constraints += [size >= 0, size <= length]
        self.constraints += [z3.Or(*[c == a for a in alphabet]) for c in chars]
        if not nullable:
            self.constraints.append(z3.Not(null))
        return String(chars, size, null)

    def rows(self, count: int, make) -> list:
        """A table of at most `count` rows: each with whether it is there."""
        return [(z3.Bool(self.fresh("present")), make()) for _ in range(count)]


class Value:
    def __init__(self, v, null, literal):
        self.v, self.null, self.literal = v, null, literal

    def eq(self, other) -> Truth:
        return known(self.v == other.v, self.null, other.null)

    def le(self, other) -> Truth:
        return known(self.v <= other.v, self.null, other.null)

    def lt(self, other) -> Truth:
        return known(self.v < other.v, self.null, other.null)

    def is_null(self) -> Truth:
        return two_valued(self.null)

    def sql(self, model) -> str:
        if z3.is_true(model.eval(self.null, model_completion=True)):
            return "NULL"
        return self.literal(model.eval(self.v, model_completion=True).as_long())


class String:
    def __init__(self, chars, size, null):
        self.chars, self.size, self.null = chars, size, null

    def at(self, i: int):
        return z3.If(i < self.size, self.chars[i], 32) if i < len(self.chars) else z3.IntVal(32)

    def sql(self, model) -> str:
        if z3.is_true(model.eval(self.null, model_completion=True)):
            return "NULL"
        size = model.eval(self.size, model_completion=True).as_long()
        text = "".join(chr(model.eval(c, model_completion=True).as_long()) for c in self.chars[:size])
        return "N'" + text.replace("'", "''") + "'"

    def is_null(self) -> Truth:
        return two_valued(self.null)


def fold(c):
    return z3.If(z3.And(c >= 65, c <= 90), c + 32, c)


def same(a: String, b: String) -> Truth:
    """`=` under a case-insensitive collation: the shorter is padded with spaces."""
    width = max(len(a.chars), len(b.chars))
    return known(z3.And(*[fold(a.at(i)) == fold(b.at(i)) for i in range(width)]), a.null, b.null)


def concat(*parts: String) -> String:
    """CONCAT: NULL is the empty string, and trailing spaces are kept."""
    sizes = [z3.If(p.null, 0, p.size) for p in parts]
    total = z3.Sum(*sizes)
    chars = []
    for i in range(sum(len(p.chars) for p in parts)):
        found, start = z3.IntVal(32), z3.IntVal(0)
        for p, size in zip(parts, sizes):
            for j, c in enumerate(p.chars):
                found = z3.If(z3.And(j < size, start + j == i), c, found)
            start = start + size
        chars.append(found)
    return String(chars, total, z3.BoolVal(False))


def contains(value: String, part: String) -> Truth:
    """`value LIKE N'%' + part + N'%'`, for a part with no wildcard character."""
    places = []
    for start in range(len(value.chars) + 1):
        places.append(z3.And(start + part.size <= value.size,
                             *[z3.Implies(j < part.size, fold(value.at(start + j)) == fold(part.at(j)))
                               for j in range(len(part.chars))]))
    return known(z3.Or(*places), value.null, part.null)


def exists(rows: list, condition) -> Truth:
    return two_valued(z3.Or(*[z3.And(present, condition(row).t) for present, row in rows]))


def present_rows(model, rows: list, columns: list[str]) -> list[str]:
    return ["(" + ", ".join(row[c].sql(model) for c in columns) + ")"
            for present, row in rows if z3.is_true(model.eval(present, model_completion=True))]


def filled(table: str, rows: list[str]) -> str:
    return f"INSERT INTO {table} VALUES {', '.join(rows)};\n" if rows else ""


# ---------------------------------------------------------------------------- the encodings
# Each returns (truth, bounds, ddl, script(model) -> the batch whose one result is 1 where the original text is TRUE).

def price(money_column: str):
    def make(e: Encoding, text: str):
        def key():
            return e.integer("key")

        deal = {c: key() for c in ("StockItemID", "CustomerID", "BuyingGroupID", "CustomerCategoryID", "StockGroupID")}
        deal |= {money_column: key(), "StartDate": e.date("start", False), "EndDate": e.date("end", False)}
        given = {n: e.integer(n, False) for n in ("StockItemID", "CustomerID", "BuyingGroupID", "CustomerCategoryID")}
        pricing = e.date("pricing", False)
        groups = e.rows(ROWS, lambda: {"StockItemID": e.integer("i", False), "StockGroupID": e.integer("g", False)})
        truth = None
        for c in ("StockItemID", "CustomerID", "BuyingGroupID", "CustomerCategoryID"):
            term = deal[c].eq(given[c]) | deal[c].is_null()
            truth = term if truth is None else truth & term
        truth &= deal["StockGroupID"].is_null() | exists(
            groups, lambda g: g["StockItemID"].eq(given["StockItemID"]) & g["StockGroupID"].eq(deal["StockGroupID"]))
        truth &= ~deal[money_column].is_null()
        truth &= deal["StartDate"].le(pricing) & pricing.le(deal["EndDate"])
        columns = list(deal)
        ddl = ["CREATE TABLE dbo.Deals (" + ", ".join(
            f"{c} {'date' if c.endswith('Date') else 'int'} NULL" for c in columns) + ")",
            "CREATE TABLE Warehouse.StockItemStockGroups (StockItemID int, StockGroupID int)"]

        def script(model) -> str:
            row = "(" + ", ".join(deal[c].sql(model) for c in columns) + ")"
            declared = "".join(f"DECLARE @{n} int = {v.sql(model)};\n" for n, v in given.items())
            return (declared + f"DECLARE @PricingDate date = {pricing.sql(model)};\n" + filled("dbo.Deals", [row])
                    + filled("Warehouse.StockItemStockGroups",
                             present_rows(model, groups, ["StockItemID", "StockGroupID"]))
                    + f"SELECT COUNT(*) FROM dbo.Deals AS sd WHERE {text};")

        return truth, [f"at most {ROWS} rows in the subquery"], ddl, script

    return make


def unpicked_orders(e: Encoding, text: str):
    """`IF EXISTS (an order asked for that was not put in @InvoicesToGenerate)`: the table variable is filled by the
    procedure, so its filling query is part of the condition."""
    asked = e.rows(2, lambda: {"OrderID": e.integer("asked", False)})
    orders = e.rows(2, lambda: {"OrderID": e.integer("order", False), "Picked": e.date("picked")})
    invoices = e.rows(2, lambda: {"OrderID": e.integer("invoiced")})
    for table in (asked, orders):                                    # primary keys
        e.constraints.append(z3.Implies(z3.And(table[0][0], table[1][0]), table[0][1]["OrderID"].v != table[1][1]["OrderID"].v))

    def generated(order_id):
        return exists(orders, lambda o: o["OrderID"].eq(order_id) & ~o["Picked"].is_null()) & ~exists(
            invoices, lambda i: i["OrderID"].eq(order_id))

    truth = exists(asked, lambda a: ~generated(a["OrderID"]))
    ddl = ["CREATE TABLE Sales.Orders (OrderID int PRIMARY KEY, PickingCompletedWhen date NULL)",
           "CREATE TABLE Sales.Invoices (OrderID int NULL)"]

    def script(model) -> str:
        return ("DECLARE @OrdersToInvoice TABLE (OrderID int PRIMARY KEY);\n"
                "DECLARE @InvoicesToGenerate TABLE (OrderID int PRIMARY KEY);\n"
                + filled("@OrdersToInvoice", present_rows(model, asked, ["OrderID"]))
                + filled("Sales.Orders", present_rows(model, orders, ["OrderID", "Picked"]))
                + filled("Sales.Invoices", present_rows(model, invoices, ["OrderID"]))
                + "INSERT INTO @InvoicesToGenerate SELECT oti.OrderID FROM @OrdersToInvoice AS oti "
                  "INNER JOIN Sales.Orders AS o ON oti.OrderID = o.OrderID WHERE NOT EXISTS (SELECT 1 FROM "
                  "Sales.Invoices AS i WHERE i.OrderID = oti.OrderID) AND o.PickingCompletedWhen IS NOT NULL;\n"
                  f"SELECT CASE WHEN EXISTS {text} THEN 1 ELSE 0 END;")

    return truth, ["at most 2 rows a table"], ddl, script


def not_invoiced_and_picked(e: Encoding, text: str):
    order = {"OrderID": e.integer("o", False), "Picked": e.date("picked")}
    invoices = e.rows(ROWS, lambda: {"OrderID": e.integer("invoiced")})
    truth = ~exists(invoices, lambda i: i["OrderID"].eq(order["OrderID"])) & ~order["Picked"].is_null()
    ddl = ["CREATE TABLE dbo.o (OrderID int, PickingCompletedWhen date NULL)",
           "CREATE TABLE Sales.Invoices (OrderID int NULL)"]

    def script(model) -> str:
        return (filled("dbo.o", [f"({order['OrderID'].sql(model)}, {order['Picked'].sql(model)})"])
                + filled("Sales.Invoices", present_rows(model, invoices, ["OrderID"]))
                + f"SELECT COUNT(*) FROM dbo.o AS o CROSS JOIN (SELECT OrderID FROM dbo.o) AS oti WHERE {text};")

    return truth, [f"at most {ROWS} rows in the subquery"], ddl, script


def supplier_search(e: Encoding, text: str):
    name, full, preferred = e.string("supplier", 3), e.string("full", 2), e.string("preferred", 2)
    search = e.string("search", 2)
    space = String([z3.IntVal(32)], z3.IntVal(1), z3.BoolVal(False))
    truth = contains(concat(name, space, full, space, preferred), search)
    ddl = ["CREATE TABLE dbo.s (SupplierName nvarchar(100) NULL)",
           "CREATE TABLE dbo.p (FullName nvarchar(50) NULL, PreferredName nvarchar(50) NULL)"]

    def script(model) -> str:
        return (f"DECLARE @SearchText nvarchar(1000) = {search.sql(model)};\n"
                + filled("dbo.s", [f"({name.sql(model)})"])
                + filled("dbo.p", [f"({full.sql(model)}, {preferred.sql(model)})"])
                + f"SELECT COUNT(*) FROM dbo.s AS s CROSS JOIN dbo.p AS p WHERE {text};")

    return truth, ["column strings of at most 3 and 2 characters, a search of 2", "ASCII letters, digits and spaces",
                   "no wildcard in the search text"], ddl, script


def otherwise(value: Value, default: int) -> Value:
    """ISNULL and COALESCE with a constant that converts to the value's type."""
    return Value(z3.If(value.null, default, value.v), z3.BoolVal(False), value.literal)


LAST_DAY = (datetime.date(9999, 12, 31) - EPOCH).days * TICKS_A_DAY           # '99991231' as a datetime


def orders_of_customer(e: Encoding, text: str):
    code, wanted = e.string("code", 10, False), e.string("wanted", 10)
    moment, since, until = e.moment("ordered", False), e.moment("from"), e.moment("to")
    truth = same(code, wanted) & otherwise(since, 0).le(moment) & moment.lt(otherwise(until, LAST_DAY))
    ddl = ["CREATE TABLE dbo.c (CustomerCode varchar(10) NOT NULL)", "CREATE TABLE dbo.o (OrderDate datetime NOT NULL)"]

    def script(model) -> str:
        return (f"DECLARE @CustomerCode varchar(10) = {wanted.sql(model)};\n"
                f"DECLARE @FromDate datetime = {since.sql(model)}, @ToDate datetime = {until.sql(model)};\n"
                + filled("dbo.c", [f"({code.sql(model)})"]) + filled("dbo.o", [f"({moment.sql(model)})"])
                + f"SELECT COUNT(*) FROM dbo.c AS c CROSS JOIN dbo.o AS o WHERE {text};")

    return truth, ["ASCII letters, digits and spaces"], ddl, script


def list_price_on(e: Encoding, text: str):
    product, history = e.integer("product", False), e.integer("history", False)
    wanted, ordered = e.integer("wanted"), e.moment("ordered")
    start, end = e.moment("start", False), e.moment("end")
    truth = (product.eq(history) & product.eq(wanted) & start.le(ordered)
             & ordered.le(otherwise(end, LAST_DAY)))
    ddl = ["CREATE TABLE dbo.p (ProductID int NOT NULL)",
           "CREATE TABLE dbo.plph (ProductID int NOT NULL, StartDate datetime NOT NULL, EndDate datetime NULL)"]

    def script(model) -> str:
        return (f"DECLARE @ProductID int = {wanted.sql(model)};\n"
                f"DECLARE @OrderDate datetime = {ordered.sql(model)};\n"
                + filled("dbo.p", [f"({product.sql(model)})"])
                + filled("dbo.plph", [f"({history.sql(model)}, {start.sql(model)}, {end.sql(model)})"])
                + f"SELECT COUNT(*) FROM dbo.p AS p CROSS JOIN dbo.plph AS plph WHERE {text};")

    return truth, [], ddl, script


def individual_contact(e: Encoding, text: str):
    people = e.rows(ROWS, lambda: {"BusinessEntityID": e.integer("person", False)})
    customers = e.rows(ROWS, lambda: {"PersonID": e.integer("customer"), "StoreID": e.integer("store")})
    wanted = e.integer("wanted", False)
    truth = exists(people, lambda p: p["BusinessEntityID"].eq(wanted) & exists(
        customers, lambda c: c["PersonID"].eq(p["BusinessEntityID"]) & c["StoreID"].is_null()))
    ddl = ["CREATE TABLE Person.Person (BusinessEntityID int)", "CREATE TABLE Sales.Customer (PersonID int, StoreID int)"]

    def script(model) -> str:
        return (f"DECLARE @PersonID int = {wanted.sql(model)};\n"
                + filled("Person.Person", present_rows(model, people, ["BusinessEntityID"]))
                + filled("Sales.Customer", present_rows(model, customers, ["PersonID", "StoreID"]))
                + f"SELECT CASE WHEN EXISTS {text} THEN 1 ELSE 0 END;")

    return truth, [f"at most {ROWS} rows a table"], ddl, script


def vendor_contact(e: Encoding, text: str):
    vendors = e.rows(ROWS, lambda: {"BusinessEntityID": e.integer("vendor", False)})
    contacts = e.rows(ROWS, lambda: {"BusinessEntityID": e.integer("entity", False), "PersonID": e.integer("person", False)})
    wanted = e.integer("wanted", False)
    truth = exists(vendors, lambda v: exists(
        contacts, lambda c: c["BusinessEntityID"].eq(v["BusinessEntityID"]) & c["PersonID"].eq(wanted)))
    ddl = ["CREATE TABLE Purchasing.Vendor (BusinessEntityID int)",
           "CREATE TABLE Person.BusinessEntityContact (BusinessEntityID int, PersonID int)"]

    def script(model) -> str:
        return (f"DECLARE @PersonID int = {wanted.sql(model)};\n"
                + filled("Purchasing.Vendor", present_rows(model, vendors, ["BusinessEntityID"]))
                + filled("Person.BusinessEntityContact", present_rows(model, contacts, ["BusinessEntityID", "PersonID"]))
                + f"SELECT CASE WHEN EXISTS {text} THEN 1 ELSE 0 END;")

    return truth, [f"at most {ROWS} rows a table"], ddl, script


def customer_without_orders(e: Encoding, text: str):
    customer = e.integer("customer", False)
    orders = e.rows(ROWS, lambda: {"CustomerId": e.integer("ordered", False)})
    truth = ~exists(orders, lambda o: o["CustomerId"].eq(customer))
    ddl = ["CREATE TABLE dbo.c (CustomerId int)", "CREATE TABLE sales.[Order] (CustomerId int)"]

    def script(model) -> str:
        return (filled("dbo.c", [f"({customer.sql(model)})"])
                + filled("sales.[Order]", present_rows(model, orders, ["CustomerId"]))
                + f"SELECT COUNT(*) FROM dbo.c AS c WHERE {text};")

    return truth, [f"at most {ROWS} rows in the subquery"], ddl, script


W = "WideWorldImporters."
ENCODINGS = {
    (W + "Website.CalculateCustomerPrice", 34): price("UnitPrice"),
    (W + "Website.CalculateCustomerPrice", 51): price("DiscountAmount"),
    (W + "Website.InvoiceCustomerOrders", 43): unpicked_orders,
    (W + "Website.InvoiceCustomerOrders", 39): not_invoiced_and_picked,
    (W + "Website.SearchForSuppliers", 21): supplier_search,
    ("RetailSample.sales.uspGetOrdersByCustomer", 19): orders_of_customer,
    ("AdventureWorks2022.dbo.ufnGetContactInformation", 57): individual_contact,
    ("AdventureWorks2022.dbo.ufnGetContactInformation", 27): vendor_contact,
    ("RetailSample.ref.trCustomer_SoftDelete", 24): customer_without_orders,
    ("AdventureWorks2022.dbo.ufnGetProductListPrice", 11): list_price_on,
}
SCHEMAS = ("Warehouse", "Sales", "Person", "Purchasing")
CATALOG = "reads SQL Server's catalog views, which hold no test data: nothing the generator loads can change it"


# ---------------------------------------------------------------------------- solving and checking

def solve(predicate: dict) -> dict:
    key = (predicate["artefact"], predicate["line"])
    found = {"artefact": predicate["artefact"], "line": predicate["line"], "clause": predicate["clause"],
             "score": predicate["score"]}
    if key not in ENCODINGS:
        why = CATALOG if "sys." in predicate["text"] or "schema_id" in predicate["text"] else "no encoding was written"
        return found | {"status": "unmodelled", "why": why}
    encoding = Encoding()
    truth, bounds, ddl, script = ENCODINGS[key](encoding, predicate["text"])
    collation = "Latin1_General_100_CI_AS" if key[0].startswith("WideWorld") else "SQL_Latin1_General_CP1_CI_AS"
    database = f"migrt_spike_z3_{uuid.uuid4().hex[:8]}"
    address = common.address()

    def connect(name):
        return Connection(address.host, address.port, address.login, address.password, name)

    goals = {}
    with connect("master") as master:
        master.query(f"CREATE DATABASE {database} COLLATE {collation}")
    try:
        with connect(database) as conn:
            for schema in SCHEMAS:
                conn.query(f"CREATE SCHEMA {schema}")
            for statement in ddl:
                conn.query(statement)
        for goal, wanted, expected in (("true", truth.t, 1), ("not_true", z3.Not(truth.t), 0)):
            solver = z3.Solver()
            solver.set("timeout", TIMEOUT_MS)
            solver.add(*encoding.constraints, wanted)
            started = time.perf_counter()
            status = solver.check()
            seconds = time.perf_counter() - started
            goals[goal] = {"status": str(status), "seconds": seconds}
            if status == z3.sat:
                batch = script(solver.model())
                with connect(database) as conn:
                    conn.query("BEGIN TRANSACTION")
                    result = conn.execute(batch)
                    conn.query("IF @@TRANCOUNT > 0 ROLLBACK")
                if result.errors:
                    goals[goal] |= {"confirmed": False, "error": result.errors[0].text, "batch": batch}
                    continue
                [(_, rows)] = result.result_sets
                confirmed = (rows[0][0] > 0) == bool(expected)
                goals[goal] |= {"confirmed": confirmed} | ({} if confirmed else {"batch": batch})
    finally:
        with connect("master") as master:
            master.query(f"ALTER DATABASE {database} SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE {database}")
    sound = all(g["status"] == "unsat" or g.get("confirmed") for g in goals.values())
    status = "unmodelled" if not sound else "partly" if bounds else "modelled"
    return found | {"status": status, "bounds": bounds, "goals": goals}


def main() -> None:
    lists = select_predicates.select()
    result = {"solver": z3.get_version_string(), "predicates_in_corpus": lists["predicates"]}
    solved: dict = {}
    for name in ("chosen", "chosen_data"):
        rows = []
        for predicate in lists[name]:
            key = (predicate["artefact"], predicate["line"])
            if key not in solved:
                solved[key] = [solve(predicate) for _ in range(3)]     # solve times vary: each three times
            first = solved[key][0]
            for goal in first.get("goals", {}):
                first["goals"][goal]["seconds"] = sorted(s["goals"][goal]["seconds"] for s in solved[key])[1]
            rows.append(first | {"text": predicate["text"]})
            print(name, predicate["artefact"], predicate["line"], first["status"],
                  {g: (v["status"], v.get("confirmed")) for g, v in first.get("goals", {}).items()}, flush=True)
        result[name] = rows
    common.write("z3", result)


if __name__ == "__main__":
    main()
