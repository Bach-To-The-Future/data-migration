"""HAND CONVERSION (issue #84) of WideWorldImporters.Website.InvoiceCustomerOrders, standing in for generated code: the
generator leaves all of it as manual work. `# cp` lines are the checkpoints the tracing spike takes.

`OrdersToInvoice` is a DataFrame of one column, OrderID."""
from pyspark.sql import Window
from pyspark.sql import functions as F

import migrt_spark
from generated.sequences import SEQUENCES

DB = "`WideWorldImporters`"
ORDERS = f"{DB}.`Sales`.`Orders`"
ORDER_LINES = f"{DB}.`Sales`.`OrderLines`"
INVOICES = f"{DB}.`Sales`.`Invoices`"
INVOICE_LINES = f"{DB}.`Sales`.`InvoiceLines`"
CUSTOMERS = f"{DB}.`Sales`.`Customers`"
CUSTOMER_TRANSACTIONS = f"{DB}.`Sales`.`CustomerTransactions`"
STOCK_ITEMS = f"{DB}.`Warehouse`.`StockItems`"
HOLDINGS = f"{DB}.`Warehouse`.`StockItemHoldings`"
STOCK_TRANSACTIONS = f"{DB}.`Warehouse`.`StockItemTransactions`"
TRANSACTION_TYPES = f"{DB}.`Application`.`TransactionTypes`"
TO_GENERATE = "@InvoicesToGenerate"


def _draw(ss, sequence: str, count: int) -> int:
    start, step = SEQUENCES[sequence]
    return ss.next_sequence_values(sequence, count, start=start, increment=step) if count else start


def _numbered(ss, frame, sequence: str, column: str, order: list, count: int):
    first = _draw(ss, sequence, count)
    step = SEQUENCES[sequence][1]
    return frame.withColumn(column, (F.lit(first) + (F.row_number().over(Window.orderBy(*order)) - 1) * F.lit(step))
                            .cast("int"))


def InvoiceCustomerOrders(ss, *, OrdersToInvoice, PackedByPersonID, InvoicedByPersonID) -> object:
    spark = ss.spark
    spark.conf.set("spark.sql.ansi.enabled", "true")
    ss.set_xact_abort(True)
    ss.create_table_variable(migrt_spark.TableSpec(
        TO_GENERATE, "WideWorldImporters", "dbo", TO_GENERATE,
        (migrt_spark.Column("OrderID", "int", False), migrt_spark.Column("InvoiceID", "int", False),
         migrt_spark.Column("TotalDryItems", "int", False), migrt_spark.Column("TotalChillerItems", "int", False)),
        (migrt_spark.Unique("PK_InvoicesToGenerate", ("OrderID",), primary=True),), transactional=False))
    attempt = ss.try_catch()
    with attempt:
        picked = (OrdersToInvoice.join(ss.table(ORDERS).where(F.col("PickingCompletedWhen").isNotNull()), "OrderID")
                  .join(ss.table(INVOICES).select("OrderID"), "OrderID", "left_anti")
                  .select("OrderID"))
        lines = (ss.table(ORDER_LINES).alias("ol")
                 .join(ss.table(STOCK_ITEMS).alias("si"), F.col("ol.StockItemID") == F.col("si.StockItemID"))
                 .groupBy(F.col("ol.OrderID"))
                 .agg(F.sum(F.when(F.col("si.IsChillerStock") != F.lit(False), 0).otherwise(1)).alias("TotalDryItems"),
                      F.sum(F.when(F.col("si.IsChillerStock") != F.lit(False), 1).otherwise(0))
                      .alias("TotalChillerItems")))
        found = picked.join(lines, "OrderID", "left")
        count = picked.count()
        made = _numbered(ss, found, "Sequences.InvoiceID", "InvoiceID", [F.col("OrderID")], count)
        ss.insert(TO_GENERATE, made.select(
            "OrderID", "InvoiceID", F.coalesce(F.col("TotalDryItems"), F.lit(0)).cast("int").alias("TotalDryItems"),
            F.coalesce(F.col("TotalChillerItems"), F.lit(0)).cast("int").alias("TotalChillerItems")))
        pass  # cp
        missing = OrdersToInvoice.join(ss.table(TO_GENERATE), "OrderID", "left_anti")
        if missing.limit(1).count() > 0:
            ss.print("At least one order ID either does not exist, is not picked, or is already invoiced")
            pass  # cp
            pass  # cp
            ss.throw(51000, "At least one orderID either does not exist, is not picked, or is already invoiced", 1)
        pass  # cp
        ss.begin_transaction()
        pass  # cp
        itg = ss.table(TO_GENERATE).alias("itg")
        o = ss.table(ORDERS).alias("o")
        c = ss.table(CUSTOMERS).alias("c")
        btc = ss.table(CUSTOMERS).alias("btc")
        event_time = F.date_format(F.current_timestamp(), "yyyy-MM-dd'T'HH:mm:ss")
        now = F.current_timestamp().cast("timestamp_ntz")
        invoices = (itg.join(o, F.col("itg.OrderID") == F.col("o.OrderID"))
                    .join(c, F.col("o.CustomerID") == F.col("c.CustomerID"))
                    .join(btc, F.col("btc.CustomerID") == F.col("c.BillToCustomerID"))
                    .select(F.col("itg.InvoiceID").alias("InvoiceID"), F.col("c.CustomerID").alias("CustomerID"),
                            F.col("c.BillToCustomerID").alias("BillToCustomerID"), F.col("itg.OrderID").alias("OrderID"),
                            F.col("c.DeliveryMethodID").alias("DeliveryMethodID"),
                            F.col("o.ContactPersonID").alias("ContactPersonID"),
                            F.col("btc.PrimaryContactPersonID").alias("AccountsPersonID"),
                            F.col("o.SalespersonPersonID").alias("SalespersonPersonID"),
                            F.lit(PackedByPersonID).alias("PackedByPersonID"),
                            F.current_date().alias("InvoiceDate"),
                            F.col("o.CustomerPurchaseOrderNumber").alias("CustomerPurchaseOrderNumber"),
                            F.lit(False).alias("IsCreditNote"), F.lit(None).cast("string").alias("CreditNoteReason"),
                            F.lit(None).cast("string").alias("Comments"),
                            F.concat(F.col("c.DeliveryAddressLine1"), F.lit(", "), F.col("c.DeliveryAddressLine2"))
                            .alias("DeliveryInstructions"),
                            F.lit(None).cast("string").alias("InternalComments"),
                            F.col("itg.TotalDryItems").alias("TotalDryItems"),
                            F.col("itg.TotalChillerItems").alias("TotalChillerItems"),
                            F.col("c.DeliveryRun").alias("DeliveryRun"), F.col("c.RunPosition").alias("RunPosition"),
                            F.concat(F.lit('{"Events": [{"Event":"Ready for collection","EventTime":"'), event_time,
                                     F.lit('","ConNote":"EAN-125-'),
                                     (F.col("itg.InvoiceID") + F.lit(1050)).cast("string"), F.lit('"}]}'))
                            .alias("ReturnedDeliveryData"),
                            F.lit(InvoicedByPersonID).alias("LastEditedBy"), now.alias("LastEditedWhen")))
        ss.insert(INVOICES, invoices)
        pass  # cp
        ol = ss.table(ORDER_LINES).alias("ol")
        si = ss.table(STOCK_ITEMS).alias("si")
        sih = ss.table(HOLDINGS).alias("sih")
        amount = F.col("ol.PickedQuantity") * F.col("ol.UnitPrice")
        tax = F.round(amount * F.col("ol.TaxRate") / F.lit(100.0).cast("decimal(4,1)"), 2)
        joined = (ss.table(TO_GENERATE).alias("itg").join(ol, F.col("itg.OrderID") == F.col("ol.OrderID"))
                  .join(si, F.col("ol.StockItemID") == F.col("si.StockItemID"))
                  .join(sih, F.col("si.StockItemID") == F.col("sih.StockItemID")))
        line_rows = joined.select(
            F.col("ol.OrderID").alias("_order"), F.col("ol.OrderLineID").alias("_line"),
            F.col("itg.InvoiceID").alias("InvoiceID"), F.col("ol.StockItemID").alias("StockItemID"),
            F.col("ol.Description").alias("Description"), F.col("ol.PackageTypeID").alias("PackageTypeID"),
            F.col("ol.PickedQuantity").alias("Quantity"), F.col("ol.UnitPrice").alias("UnitPrice"),
            F.col("ol.TaxRate").alias("TaxRate"), tax.cast("decimal(18,2)").alias("TaxAmount"),
            F.round(F.col("ol.PickedQuantity") * (F.col("ol.UnitPrice") - F.col("sih.LastCostPrice")), 2)
            .cast("decimal(18,2)").alias("LineProfit"),
            (F.round(amount, 2) + tax).cast("decimal(18,2)").alias("ExtendedPrice"),
            F.lit(InvoicedByPersonID).alias("LastEditedBy"), now.alias("LastEditedWhen"))
        line_count = line_rows.count()
        ss.insert(INVOICE_LINES, _numbered(ss, line_rows, "Sequences.InvoiceLineID", "InvoiceLineID",
                                           [F.col("_order"), F.col("_line")], line_count).drop("_order", "_line"))
        pass  # cp
        issue = ss.table(TRANSACTION_TYPES).where(F.col("TransactionTypeName") == F.lit("Stock Issue"))
        issue_type = issue.select("TransactionTypeID").collect()
        issue_id = issue_type[0]["TransactionTypeID"] if issue_type else None
        il = ss.table(INVOICE_LINES).alias("il")
        i = ss.table(INVOICES).alias("i")
        stock_rows = (ss.table(TO_GENERATE).alias("itg").join(il, F.col("itg.InvoiceID") == F.col("il.InvoiceID"))
                      .join(i, F.col("il.InvoiceID") == F.col("i.InvoiceID"))
                      .select(F.col("il.InvoiceID").alias("_invoice"), F.col("il.InvoiceLineID").alias("_line"),
                              F.col("il.StockItemID").alias("StockItemID"),
                              F.lit(issue_id).cast("int").alias("TransactionTypeID"),
                              F.col("i.CustomerID").alias("CustomerID"), F.col("i.InvoiceID").alias("InvoiceID"),
                              F.lit(None).cast("int").alias("SupplierID"),
                              F.lit(None).cast("int").alias("PurchaseOrderID"),
                              now.alias("TransactionOccurredWhen"),
                              (F.lit(0) - F.col("il.Quantity")).cast("decimal(18,3)").alias("Quantity"),
                              F.lit(InvoicedByPersonID).alias("LastEditedBy"), now.alias("LastEditedWhen")))
        stock_count = stock_rows.count()
        ss.insert(STOCK_TRANSACTIONS, _numbered(ss, stock_rows, "Sequences.TransactionID", "StockItemTransactionID",
                                                [F.col("_invoice"), F.col("_line")], stock_count)
                  .drop("_invoice", "_line"))
        pass  # cp
        totals = (ss.table(INVOICE_LINES)
                  .join(ss.table(TO_GENERATE).select("InvoiceID"), "InvoiceID", "left_semi")
                  .groupBy("StockItemID").agg(F.sum(F.col("Quantity")).alias("TotalQuantity")).collect())
        if totals:
            taken = F.create_map(*[x for r in totals for x in (F.lit(r["StockItemID"]), F.lit(r["TotalQuantity"]))])
            ss.update(HOLDINGS, set={
                "QuantityOnHand": (F.col("QuantityOnHand") - taken[F.col("StockItemID")]).cast("int"),
                "LastEditedBy": F.lit(InvoicedByPersonID), "LastEditedWhen": now},
                where=F.col("StockItemID").isin([r["StockItemID"] for r in totals]))
        pass  # cp
        sale = ss.table(TRANSACTION_TYPES).where(F.col("TransactionTypeName") == F.lit("Customer Invoice"))
        sale_type = sale.select("TransactionTypeID").collect()
        sale_id = sale_type[0]["TransactionTypeID"] if sale_type else None
        sums = ss.table(INVOICE_LINES).groupBy("InvoiceID").agg(
            F.sum(F.col("ExtendedPrice") - F.col("TaxAmount")).alias("excluding"),
            F.sum("TaxAmount").alias("tax"), F.sum("ExtendedPrice").alias("total"))
        customer_rows = (ss.table(TO_GENERATE).alias("itg")
                         .join(ss.table(INVOICES).alias("i"), F.col("itg.InvoiceID") == F.col("i.InvoiceID"))
                         .join(sums.alias("s"), F.col("s.InvoiceID") == F.col("itg.InvoiceID"), "left")
                         .select(F.col("i.BillToCustomerID").alias("CustomerID"),
                                 F.lit(sale_id).cast("int").alias("TransactionTypeID"),
                                 F.col("itg.InvoiceID").alias("InvoiceID"),
                                 F.lit(None).cast("int").alias("PaymentMethodID"),
                                 F.current_date().alias("TransactionDate"),
                                 F.col("s.excluding").cast("decimal(18,2)").alias("AmountExcludingTax"),
                                 F.col("s.tax").cast("decimal(18,2)").alias("TaxAmount"),
                                 F.col("s.total").cast("decimal(18,2)").alias("TransactionAmount"),
                                 F.col("s.total").cast("decimal(18,2)").alias("OutstandingBalance"),
                                 F.lit(None).cast("date").alias("FinalizationDate"),
                                 F.lit(InvoicedByPersonID).alias("LastEditedBy"), now.alias("LastEditedWhen")))
        customer_count = customer_rows.count()
        ss.insert(CUSTOMER_TRANSACTIONS, _numbered(ss, customer_rows, "Sequences.TransactionID",
                                                   "CustomerTransactionID", [F.col("InvoiceID")], customer_count))
        pass  # cp
        ss.commit_transaction()
        pass  # cp
    if attempt.error:
        with ss.handling(attempt.error):
            if ss.xact_state() != 0:
                ss.rollback_transaction()
                pass  # cp
            pass  # cp
            ss.print("Unable to invoice these orders")
            pass  # cp
            pass  # cp
            ss.rethrow()
    pass  # cp
    return ss.result(0, {}, [])
