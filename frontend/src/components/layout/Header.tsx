import { useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { BookOpen, LifeBuoy, Menu, MessageSquarePlus, Plus, X } from 'lucide-react'
import { UserBadge } from './UserBadge'
import { FeedbackDialog } from '@/components/shared/FeedbackDialog'
import { ThemeToggle } from '@/components/shared/ThemeToggle'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { useAuth } from '@/lib/auth'
import { cn } from '@/lib/utils'
import { TEXT_BUTTON_CLASS } from '@/lib/controlStyles'

interface HeaderProps {
  mobileOpen: boolean
  onMobileToggle: () => void
  showSupportButton?: boolean
  supportOpen?: boolean
  onSupportToggle?: () => void
}

export function Header({
  mobileOpen,
  onMobileToggle,
  showSupportButton = false,
  supportOpen = false,
  onSupportToggle,
}: HeaderProps) {
  const location = useLocation()
  const { isOperator } = useAuth()
  const canSubmitAnalysis = isOperator
  const [feedbackOpen, setFeedbackOpen] = useState(false)

  return (
    <header data-testid="app-header" className="sticky top-0 z-50 border-b border-border-default bg-surface-card/95 backdrop-blur-sm">
      <div className="flex h-14 items-center justify-between px-4 sm:px-6 lg:px-8">
        <div className="flex items-center gap-4">
          {/* Mobile menu toggle — visible only on small screens */}
          <button
            type="button"
            data-testid="mobile-menu-toggle"
            onClick={onMobileToggle}
            className="rounded-md p-1.5 text-text-secondary hover:bg-surface-hover hover:text-text-primary transition-colors md:hidden"
            aria-label={mobileOpen ? 'Close menu' : 'Open menu'}
          >
            {mobileOpen ? <X className="h-5 w-5" /> : <Menu className="h-5 w-5" />}
          </button>
          <Link
            to="/"
            className="font-display text-lg font-bold tracking-tight text-text-primary"
          >
            RootCoz
          </Link>
          {canSubmitAnalysis && (
            <Link
              to="/new-analysis"
              className={cn(
                'flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition-colors duration-150',
                location.pathname === '/new-analysis'
                  ? 'bg-surface-elevated text-text-primary'
                  : 'text-text-secondary hover:bg-surface-hover hover:text-text-primary',
              )}
            >
              <Plus className="h-3.5 w-3.5" />
              New Analysis
            </Link>
          )}
        </div>
        <div className="flex items-center gap-3">
          <TooltipProvider delayDuration={200}>
            <Tooltip>
              <TooltipTrigger asChild>
                <a
                  href="https://myk-org.github.io/rootcoz/"
                  target="_blank"
                  rel="noopener noreferrer"
                  className={TEXT_BUTTON_CLASS}
                >
                  <BookOpen className="h-4 w-4 shrink-0" />
                  Guide
                </a>
              </TooltipTrigger>
              <TooltipContent>User Guide</TooltipContent>
            </Tooltip>
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  onClick={() => setFeedbackOpen(true)}
                  className={TEXT_BUTTON_CLASS}
                >
                  <MessageSquarePlus className="h-4 w-4 shrink-0" />
                  Feedback
                </button>
              </TooltipTrigger>
              <TooltipContent>Send feedback</TooltipContent>
            </Tooltip>
            {showSupportButton && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    data-testid="support-chat-toggle"
                    onClick={onSupportToggle}
                    aria-label="Support Chat"
                    aria-expanded={supportOpen}
                    className={cn(
                      TEXT_BUTTON_CLASS,
                      supportOpen && 'bg-surface-elevated text-text-primary',
                    )}
                  >
                    <LifeBuoy className="h-4 w-4 shrink-0" />
                    Support
                  </button>
                </TooltipTrigger>
                <TooltipContent>Support Chat</TooltipContent>
              </Tooltip>
            )}
          </TooltipProvider>
          <ThemeToggle />
          <UserBadge />
          <FeedbackDialog open={feedbackOpen} onOpenChange={setFeedbackOpen} />
        </div>
      </div>
    </header>
  )
}
