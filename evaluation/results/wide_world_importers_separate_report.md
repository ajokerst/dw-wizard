# DW Wizard score: wide_world_importers

Engine 0.4.0, rules only, default choices, header/line grain 'separate'.

**Score on the automatic metrics: 0.853** (0 to 1, rubric weights renormalised over 6 metrics).

| Metric | Result |
|---|---|
| fact_table_identification | F1 0.667 (P 0.5, R 1.0; tp 6, fp 6, fn 0) |
| dimension_identification | F1 0.737 (P 0.583, R 1.0; tp 7, fp 5, fn 0) |
| measure_identification | F1 0.878 (P 0.857, R 0.9; tp 18, fp 3, fn 2) |
| measure_additivity | accuracy 1.0 on 18 measures |
| date_role_accuracy | F1 1.0 (P 1.0, R 1.0; tp 11, fp 0, fn 0) |
| schema_validity | valid |

Not scored here (need an expert): grain_accuracy, relationship_bridge_accuracy, scd_recommendation, evidence_uncertainty_quality.

## Facts

- FactOrder: fact_order_line, fact_order
- FactSale: fact_invoice_line, fact_invoice
- FactPurchase: fact_purchase_order_line, fact_purchase_order
- FactTransaction: fact_supplier_transaction, fact_customer_transaction
- FactMovement: fact_stock_item_transaction
- FactStockHolding: fact_stock_item_holding
- Missed: none
- Extra: fact_special_deal, fact_cold_room_temperature
- Split: {"FactOrder": ["fact_order_line", "fact_order"], "FactSale": ["fact_invoice_line", "fact_invoice"], "FactPurchase": ["fact_purchase_order_line", "fact_purchase_order"], "FactTransaction": ["fact_supplier_transaction", "fact_customer_transaction"]}

## Dimensions

- Matched: DimCity, DimCustomer, DimEmployee, DimPaymentMethod, DimStockItem, DimSupplier, DimTransactionType
- Missed: none
- Not flattened: dim_buying_group (fold into DimCustomer), dim_customer_category (fold into DimCustomer), dim_package_type (fold into DimStockItem)
- Extra: dim_delivery_method, dim_stock_group

## Per fact

### FactOrder

- Expected grain: One row per customer order line
- Predicted grain: One row per OrderLineID; One row per OrderID
- Measures missed: none
- Measures extra: none
- Date roles missed: none
- Date roles extra: none

### FactSale

- Expected grain: One row per invoice line
- Predicted grain: One row per InvoiceLineID; One row per InvoiceID
- Measures missed: none
- Measures extra: TotalChillerItems, TotalDryItems
- Date roles missed: none
- Date roles extra: none

### FactPurchase

- Expected grain: One row per purchase order line
- Predicted grain: One row per PurchaseOrderLineID; One row per PurchaseOrderID
- Measures missed: OrderedOuters, ReceivedOuters
- Measures extra: none
- Date roles missed: none
- Date roles extra: none

### FactTransaction

- Expected grain: One row per customer or supplier financial transaction
- Predicted grain: One row per SupplierTransactionID; One row per CustomerTransactionID
- Measures missed: none
- Measures extra: none
- Date roles missed: none
- Date roles extra: none

### FactMovement

- Expected grain: One row per stock-item movement transaction
- Predicted grain: One row per StockItemTransactionID
- Measures missed: none
- Measures extra: none
- Date roles missed: none
- Date roles extra: none

### FactStockHolding

- Expected grain: One row per stock item at the represented capture/load point
- Predicted grain: One row per StockItemID
- Measures missed: none
- Measures extra: LastStocktakeQuantity
- Date roles missed: none
- Date roles extra: none
