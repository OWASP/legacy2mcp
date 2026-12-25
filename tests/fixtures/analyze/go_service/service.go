package shop
import "database/sql"

var db *sql.DB

type OrderService struct{}
func (s *OrderService) Refund(id string) error { _, _ = db.Exec("refund"); return nil }
func (s *OrderService) List() { _, _ = db.Query("orders") }
func (s *OrderService) Update(id string) { _, _ = db.Exec("update") }
