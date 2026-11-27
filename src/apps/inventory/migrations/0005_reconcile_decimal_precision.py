# Generated migration to ensure inventory quantity/balance columns preserve 3 decimal places (DEF-003)
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0004_fix_unallocated_part_line_status"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
            DO $$
            DECLARE
                cols TEXT[][] := ARRAY[
                    ['inventory_part', 'min_stock'],
                    ['inventory_part', 'max_stock'],
                    ['inventory_part', 'reorder_quantity'],
                    ['inventory_stockbalance', 'on_hand'],
                    ['inventory_stockbalance', 'reserved'],
                    ['inventory_stockbalance', 'min_level'],
                    ['inventory_stockbalance', 'max_level'],
                    ['inventory_stockbalance', 'reorder_quantity'],
                    ['inventory_workorderpart', 'quantity_requested'],
                    ['inventory_workorderpart', 'quantity_issued'],
                    ['inventory_workorderpart', 'quantity_consumed'],
                    ['inventory_workorderpart', 'quantity_returned'],
                    ['inventory_partreservation', 'quantity'],
                    ['inventory_stockmovement', 'quantity'],
                    ['inventory_stockmovement', 'on_hand_delta'],
                    ['inventory_stockmovement', 'reserved_delta'],
                    ['inventory_stockmovement', 'on_hand_after'],
                    ['inventory_stockmovement', 'reserved_after']
                ];
                tbl TEXT;
                col TEXT;
                i INT;
                v_type TEXT;
                v_prec INT;
                v_scale INT;
            BEGIN
                FOR i IN 1..array_length(cols, 1) LOOP
                    tbl := cols[i][1];
                    col := cols[i][2];
                    SELECT data_type, numeric_precision, numeric_scale
                      INTO v_type, v_prec, v_scale
                      FROM information_schema.columns
                     WHERE table_schema = current_schema()
                       AND table_name = tbl
                       AND column_name = col;

                    IF FOUND AND (
                        v_type <> 'numeric'
                        OR COALESCE(v_prec, 0) < 14
                        OR COALESCE(v_scale, 0) < 3
                    ) THEN
                        EXECUTE format(
                            'ALTER TABLE %I ALTER COLUMN %I TYPE NUMERIC(14, 3) USING %I::numeric(14, 3)',
                            tbl, col, col
                        );
                    END IF;
                END LOOP;
            END $$;
            """,
            reverse_sql="",
        ),
    ]
