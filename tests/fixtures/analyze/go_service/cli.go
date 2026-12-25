package shop
import "github.com/spf13/cobra"
var rootCmd = &cobra.Command{Use: "shop", Short: "Shop commands", Long: "Manage shop operations", RunE: Execute}
func Execute(cmd *cobra.Command, args []string) error { service := &OrderService{}; service.Refund("x"); return nil }
func init() { rootCmd.AddCommand(refundCmd) }
var refundCmd = &cobra.Command{Use: "refund", Short: "Refund an order", Run: RefundCommand}
func RefundCommand(cmd *cobra.Command, args []string) {}
