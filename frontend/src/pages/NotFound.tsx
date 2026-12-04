import { Link } from "react-router";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { EmptyState } from "@/components/ui/feedback";

export default function NotFound() {
  return (
    <Card>
      <EmptyState title="Page not found" action={<Link to="/"><Button size="sm">Back to overview</Button></Link>} />
    </Card>
  );
}
