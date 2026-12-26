"""HAND CONVERSION (issue #84) of RetailSample.sales.uspCloseStaleOrders, faithful form, standing in for generated code:
the generator does not build cursors yet (issue #124). `# cp` lines are the checkpoints the tracing spike takes."""
from pyspark.sql import functions as F

ORDER = "`RetailSample`.`sales`.`Order`"
LINE = "`RetailSample`.`sales`.`OrderLine`"


def uspCloseStaleOrders(ss, *, AsOf, StaleAfter=30, DryRun=False) -> object:
    spark = ss.spark
    spark.conf.set("spark.sql.ansi.enabled", "true")
    Closed = 0
    pass  # cp
    Cancelled = 0
    pass  # cp
    stale = (ss.table(ORDER)
             .where(F.col("Status").isin(0, 1))
             .where(F.datediff(F.lit(AsOf).cast("date"), F.col("OrderDate").cast("date")) > F.lit(StaleAfter))
             .orderBy(F.col("OrderDate"), F.col("OrderId"))
             .select("OrderId", "Status"))
    pass  # cp
    rows = stale.collect()
    pass  # cp
    position = 0
    pass  # cp
    while position < len(rows):
        OrderId, Status = rows[position]["OrderId"], rows[position]["Status"]
        Lines = ss.table(LINE).where(F.col("OrderId") == F.lit(OrderId)).count()
        pass  # cp-stmt
        if Lines == 0:
            if DryRun == False:  # noqa: E712 - a NULL @DryRun is unknown in T-SQL, and takes the same branch
                ss.update(ORDER, set={"Status": F.lit(9), "Note": F.concat(
                    F.coalesce(F.concat(F.col("Note"), F.lit(" ")), F.lit("")), F.lit("[auto-cancelled: empty]"))},
                    where=F.col("OrderId") == F.lit(OrderId))
                pass  # cp-stmt
            Cancelled += 1
            pass  # cp-stmt
        elif Status == 1:
            if DryRun == False:  # noqa: E712
                ss.update(ORDER, set={"Status": F.lit(2)}, where=F.col("OrderId") == F.lit(OrderId))
                pass  # cp-stmt
            Closed += 1
            pass  # cp-stmt
        else:
            ss.print(f"Order {OrderId} is stale but not shipped; left open.")
            pass  # cp-stmt
        position += 1
        pass  # cp-iter
    pass  # cp
    pass  # cp
    result = spark.createDataFrame([(Closed, Cancelled)], "OrdersClosed int, OrdersCancelled int")
    pass  # cp
    return ss.result(0, {}, [result])
